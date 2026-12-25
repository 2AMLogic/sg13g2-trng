# Target specification — sg13g2-trng (IHP SG13G2, 1.2 V `sg13_lv` CMOS)

- **Status: PARTIALLY RATIFIED (architecture and verification scope)** — per
  [`DR-0001`](decision-records/DR-0001-target-spec.md) and the operator ruling
  of 2026-12-16 (option a). Seven rows are ratified as scope; the ten
  performance rows stay **Proposed** (see "Row status"). **No row is ratified as met**: no schematic, testbench or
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

**Status** — exactly one per row, listed under "Row status": `RATIFIED
(scope), unmeasured` or `PROPOSED (target), unmeasured`. A later characterization report gives each
row a verdict (`met`, `missed`, `unmeasured`) against the bound written here.

**Kind** (T1 item 6):

- **Det** — deterministic. Apply the row's stated operating-point, timing,
  functional or layout check in [Test conditions](#test-conditions).
- **Stat** — statistical: the bound is a distribution quantity (noise,
  mismatch). A corner sweep is evidence of its deterministic part only; it
  needs Monte Carlo evidence with recorded mismatch seeds, a sample count
  and a negative control, alongside transient-noise evidence and the
  process corners.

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
streaming handshakes. The partition is crossed by **N + 1 bits per sample
clock**: the XOR-combined `raw_bit` and each ring's own sampled bit
`ring_bit[i]` (internal signals, not ports), every one through its own
synchronizer on `clk`. The per-ring liveness RCT needs `ring_bit[i]` because
the combined bit keeps toggling while a single ring is stopped; a design that
instead places a monitor beside the samplers must carry that monitor's failure
indication across with the same synchronization and fault-handling checks. The
IF and HT benches check these crossings with the raw tap active: a stopped
ring is seen on its own `ring_bit[i]` while `raw_bit` still toggles, and
`fault_src[2]` is set.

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
| `enable` | in | 1 = operating; when 0, the rings stop and both valid signals are low |
| `clear_fault` | in | sampled on a rising `clk` edge; clears `fault` and `fault_src` and requests fresh qualification |
| `test_req` | in | pulse: re-runs the start-up test on demand |
| `raw_bit`, `raw_valid` | out | the unconditioned raw tap; **never gated** |
| `data[31:0]`, `data_valid` | out | conditioned 32-bit words |
| `data_ready` | in | consumer ready for the oldest queued word (see conditioned-stream handshake below) |
| `fault` | out | sticky: a health test latched a failure |
| `fault_src[2:0]` | out | sticky source bits: RCT, APT, ring liveness |
| `trip_count[15:0]` | out | saturating count of first trips since initialization (see below) |

**Diagnostic initialization.** After power-up, drive `enable = 0` and
`clear_fault = 1` across a rising `clk` edge. This sets `trip_count`,
`fault` and `fault_src` to zero and flushes the conditioned path. Release
`clear_fault` before enabling. Disable alone preserves the count and sticky
flags. An accepted `clear_fault` pulse while enabled clears the flags, flushes the
conditioned path and starts qualification on the next valid sample. It
preserves the count. Qualification, including `test_req` and trip-triggered
re-runs, also preserves it. Each first trip increments the count once up to
`0xffff`, where it holds until the disabled clear edge.

**Conditioned-stream handshake.** While qualified and enabled, a rising
`clk` edge with `data_valid && data_ready` transfers the oldest word in
the two-word FIFO. The head word and `data_valid` stay stable while
`data_ready` is low until transfer or a conditioned-path restart. A new CRC
block starts only with an unreserved FIFO slot at the start of the edge; it
reserves that slot through accumulation and enqueue. It consumes 128
consecutive qualified samples, starting with the sample on that edge. With
both slots queued or reserved and no block currently accumulating, no new
block takes a sample. After a dequeue frees a slot, a new block starts on the
next eligible sample. Raw sampling, the raw tap and every health test keep
running throughout backpressure.

A health trip, an accepted `test_req` or an accepted `clear_fault` while
enabled takes priority over a conditioned transfer. For each, the consumer
samples `data_valid = 0` on that rising edge, even with a word queued and
`data_ready = 1`. The edge transfers zero words and admits zero CRC samples.
It invalidates both FIFO slots, releases any reservation and clears partial
or completed-but-not-enqueued CRC state. Disable also flushes the conditioned
path. After a passing start-up test, the first new block starts
with zero CRC state on the next sample. Only words from this new block or
later can become valid.

## Operating box and verification corners

**Analog SPICE rows** (ngspice, `cornerMOSlv.lib` sections read at the pinned
PDK revision — source (P)):

| Axis | Set | Source |
|---|---|---|
| MOS process | `mos_tt`, `mos_ff`, `mos_ss`, `mos_sf`, `mos_fs` | `ihp-sg13g2/libs.tech/ngspice/models/cornerMOSlv.lib`, `.LIB` sections |
| Temperature | −40, 25, 125 °C | "extracted for the temperature range −40 °C < T < 125 °C", process spec §1.2 |
| Supply | 1.08, 1.20, 1.32 V (±10 %) | VDD row |
| Passives | `res_typ`/`res_bcs`/`res_wcs`, `cap_typ`/`cap_bcs`/`cap_wcs` | `cornerRES.lib`, `cornerCAP.lib`; swept only for a family the schematic instantiates, as a full factorial with the axes above |

The five MOS sections, three temperatures and three supplies give **45 PVT
points**. Cross each with the three settings of each instantiated passive
family. For `k` instantiated families (resistor, capacitor), the full analog
grid has `n_grid = 45 × 3^k` tuples: 45 with neither, 135 with one and
405 with both. A tuple identifies the MOS section, temperature, supply and
each applicable passive section. Nominal means `mos_tt` / 25 °C / 1.20 V
with typical sections for all instantiated passives. The nominal temperature
matches the digital library's typical corner at 25 °C, two degrees below
the PDK card's extraction temperature (TNOM = 27 °C,
`sg13g2_moslv_parm.lib` line 54) and inside its characterized range.

For each instantiated passive setting combination, check all 45 requested
MOS/temperature/supply tuples with the harness recording gate and reconcile
them with successful per-point results. Record the passive sections used
with each result. A missing tuple makes the sweep incomplete.

**Passive process controls.** For every resistor or capacitor model the
schematic instantiates, measure a device of that model using the campaign's
section-selection path. At fixed geometry, bias, temperature, supply and
MOS section, switch only its family's section through `typ`, `bcs` and
`wcs`. Hold other passive sections at typical and turn mismatch and noise
off. Record the requested and loaded sections and a model-sensitive value,
such as DC resistance at fixed current or capacitance from AC admittance
at fixed frequency. Require the three values to follow the pinned model's
corner ordering with separations above a stated numerical tolerance.
Replay the same requests with only this family forced to typical. The
values must then agree within tolerance and the same sensitivity check
must fail. Require both results for each model before accepting the grid.
The harness's all-typical self-test checks aggregate process movement.

**Digital rows** (Yosys/OpenROAD and cocotb against `sg13g2_stdcell`): the
three 1.2 V-class corners IHP ships are *paired*, not a cross product —
`sg13g2_stdcell_typ_1p20V_25C`, `sg13g2_stdcell_fast_1p32V_m40C`,
`sg13g2_stdcell_slow_1p08V_125C`. STA uses exactly these three. The 1.5 V
overdrive liberty files in the same directory are outside the operating box
and are not used.

**Mismatch corner selection (H-RAW).** With mismatch off, screen all
`n_grid` analog tuples. Rank them by increasing entropy margin
`Q_array / Q_H₀` from their jitter statistics, retaining the passive
sections in the tuple ID. Break exact ties in the axis and setting order
listed above. Select the three lowest margins. Record the screening
uncertainty interval for each margin. Include the fourth tuple if its
interval overlaps or touches the third's. Add the following three fixed
tuples, each with typical settings for every instantiated passive family.

| MOS | Temperature | Supply |
|---|---|---|
| `mos_tt` | 25 °C | 1.20 V |
| `mos_ss` | 125 °C | 1.08 V |
| `mos_ff` | −40 °C | 1.32 V |

Take the union by complete tuple ID. For example, a ranked `mos_ss` /
125 °C / 1.08 V / `res_wcs` and the fixed tuple with `res_typ` each get
their own campaign. Hold the selected supply, temperature and process
settings fixed. For every draw, load the matching mismatch section for
MOS and each instantiated passive family, with `mm_ok = 1` on the
mismatch-capable models.

| Library | Screen section | Mismatch section |
|---|---|---|
| `cornerMOSlv.lib` | `mos_*` | `mos_*_mismatch` |
| `cornerRES.lib` | `res_typ` / `res_bcs` / `res_wcs` | `res_typ_mismatch` / `res_bcs_mismatch` / `res_wcs_mismatch` |
| `cornerCAP.lib` | `cap_typ` / `cap_bcs` / `cap_wcs` | `cap_typ_mismatch` / `cap_bcs_mismatch` / `cap_wcs_mismatch` |

Record the [mismatch seed](../sim/harness/README.md#seeding-mismatch-and-monte-carlo-draws),
tuple ID and loaded sections for every draw. At each selected tuple, verify
local mismatch separately for each instantiated mismatch-capable model.
Keep the geometry, bias, process sections, temperature and supply fixed.
Disable transient noise and all other devices' mismatch. Apply at least
two distinct recorded seeds with `mm_ok = 1` on the device under test,
then replay the same seeds and sections with only its `mm_ok` set to zero.
Record a device value for each run (e.g., drain current at fixed bias,
resistance or capacitance). Require seed-to-seed spread above the stated
numerical tolerance when enabled and agreement within tolerance when
disabled. A missing or failed model check leaves the tuple unverified.
Also repeat the combined run with all mismatch disabled to verify that
its spread vanishes. Measure transient-noise spread separately with noise
on and mismatch off.

For intentional capacitors the campaign covers the pinned MIM models
`cap_cmim` and `cap_rfcmim`. The extracted `cparasitic` model scales
capacitance by the global process parameter `cap_cpara` and has no local
draw. A MOM implementation requires a separately validated local-variation
model and a revised campaign before it can be selected.

Use ≥ 1000 draws per selected tuple. Each draw's entropy bound, evaluated
from its own jitter statistics under the model of record, must meet the
H-RAW floor to count as a success. At 1000 draws, accept ≤ 4 failures.
For larger samples require a one-sided 95 % Clopper–Pearson upper limit
on the failure fraction below 1 %. Report failures, draw count and limit
for each complete tuple. All selected tuples must pass. Report their IDs,
the distinct count `n_covered` (3–7) and the `n_grid − n_covered` omitted
tuples. The pointwise yield applies only to that tuple's tested population.
Extending it to an omitted tuple requires mismatch evidence there or a
validated bound on its mismatch variation.

**Transient noise.** At each binding analog tuple for a statistical row,
run ≥ 8 fresh processes for characterization. Record the run provenance
and establish independence before using it in a statistical bound, as
specified in [Transient-noise trials](#transient-noise-trials).

**Binding corner.** For a swept bound, report the worst result over the
tuples **assigned to that row** and identify the tuple that produced it.
The expected corner in the row table guides the bench. A nominal bound is
evaluated at nominal. A functional or structural check records its vectors
or routed revision.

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
| `HT` | Online health tests (NIST SP 800-90B §4.4) | Hardware RCT and APT on the raw stream, window W = 1024, false-positive rate α ≤ 2⁻³⁰ per evaluation per test (per-test design point 2⁻⁴³, so that all N + 1 per-sample tests and the APT stay inside a 2⁻⁴⁰ block budget for N ≤ 6: C_RCT = 87, C_APT = 828 at H₀ = 0.5), plus a per-ring liveness RCT on each ring's own sampled bit, start-up holdoff and sticky fault flag | — | Det (cutoffs) | digital | — |
| `HT-FA` | Health-test false-alarm policy | A single trip gates output and re-runs the start-up test without latching; `fault` latches on a second trip during that re-run. Proposed mean intervals at `f_s` = 8.0 MHz under the healthy-source and conditional restart assumptions in the spec: first trip ≥ 1 day, spurious latch ≥ 10 years | — | Det | digital | — |
| `TTFV` | Time-to-first-valid (start-up holdoff) | ≤ 150 µs after enabling or an accepted `clear_fault` while enabled at `f_s` = 8.0 MHz (`data_valid` low until the start-up test passes and one conditioner block is ready) | — | Det | both | worst ring start-up at 8.0 MHz |
| `RATE` | Conditioned throughput | ≥ 2.0 Mbit/s sustained at the conditioned port (`tt`, 1.2 V, 25 °C, `f_s` = 8.0 MHz, `data_ready` high) | ≥ 10 Mbit/s (`f_s` = 40 MHz, inside `f_s,max`) | Det | both | nominal for throughput; entropy-binding tuple for the clock ceiling |
| `INJ` | Injection-locking / supply-ripple resilience | With ±30 mV sinusoidal `VDD` ripple at the specified sweep points from 10 kHz to 200 MHz (including dense sets around harmonics and sub-harmonics of order ≤ 16), the H-RAW floor holds or the first health-test trip gates conditioned output within 2048 samples | — | Stat | analog | entropy-binding corner |
| `PWR` | Active power (`tt`, 25 °C, 1.2 V) | ≤ 1.0 mW with `enable` high, rings running, 50 fF loads, conditioned stream flowing | ≤ 0.4 mW | Det | both | nominal point (as stated); PVT envelope reported, not bounded |
| `AREA` | Area (block bounding box) | ≤ 0.04 mm² | ≤ 0.02 mm² | Det | both | — |
| `AREA-EFF` | Area efficiency (layout economy) | `klt economy`: `bbox_tightness` = 1.0; `dead_margins_um` ≤ 5 µm on every edge; largest single empty region ≤ 10 % of the bounding box; utilization ≥ 0.40; `economy-review` verdict `pass` | utilization ≥ 0.60 | Det | both | — |
| `IF` | Interface | 32-bit valid/ready conditioned stream; raw tap never gated; sticky `fault` with source bits; on-demand test; loads per "External boundary" | — | Det | digital | — |
| `PDN` | Digital partition power delivery (T1 item 11) | All three reads of `flow/README.md` pass on the routed digital partition: `power.pdn: true` in the P&R response, `power_connectivity.status: "match"` in a gate-level `klt lvs`, and a `klt erc` supply read with one island per supply and zero `missing_tie` | — | Det | digital | — |
| `CORNERS` | PVT and statistical corner matrix | 45 analog PVT points crossed with all instantiated passive settings, three paired digital Liberty corners, mismatch Monte Carlo ≥ 1000 draws per selected tuple (fixed and lowest-margin tuples from the full screen), transient noise ≥ 8 runs per binding analog tuple | — | Det | both | — |

## Row status

Per the operator ruling of 2026-12-16 (option a, issue #1 / PR #7): the record
ratifies the **architecture and the verification scope**; every row whose
content is a performance number stays **Proposed** until revision-linked DUT
benches under `sim/` exist for it (T1 items 1, 5, 9). A Proposed row is a
planning target, not a bound anyone is held to, and moves only by a later
record that cites evidence.

| ID | Status | What is ratified (scope) / what stays open |
|---|---|---|
| `VDD` | RATIFIED (scope), unmeasured | the operating box and the corner axes it defines |
| `ENT-SRC` | RATIFIED (scope), unmeasured | the topology only — N free-running starved rings, each sampled, XOR-combined; N and the sizing law stay Proposed (open items 1, 2, 8) |
| `H-RAW` | PROPOSED (target), unmeasured | the 0.50 floor is a target; the acceptance decision is open (open items 8, 12) |
| `RAW-TAP` | PROPOSED (target), unmeasured | the tap's existence and "never gated" are in `IF`; the window `f_s,max` is Proposed |
| `H-COND` | PROPOSED (target), unmeasured | 0.99 bit/bit needs the block bound and an `h′` (open item 10) |
| `COND` | RATIFIED (scope), unmeasured | the CRC-32 128:32 function and its bit-exact model |
| `HT` | RATIFIED (scope), unmeasured | the test structure (raw RCT/APT, per-ring liveness, formulas, failure policy); numeric α and cutoffs are Proposed with `HT-FA` |
| `HT-FA` | PROPOSED (target), unmeasured | analytic under stated assumptions only; see "Bounded claims" |
| `TTFV` | PROPOSED (target), unmeasured | |
| `RATE` | PROPOSED (target), unmeasured | |
| `INJ` | PROPOSED (target), unmeasured | swept-point entropy or first-trip gating; see "Bounded claims" |
| `PWR` | PROPOSED (target), unmeasured | |
| `AREA` | PROPOSED (target), unmeasured | |
| `AREA-EFF` | PROPOSED (target), unmeasured | |
| `IF` | RATIFIED (scope), unmeasured | ports, handshakes, never-gated raw tap, the N + 1 crossings |
| `PDN` | RATIFIED (scope), unmeasured | the three-read acceptance procedure |
| `CORNERS` | RATIFIED (scope), unmeasured | the matrix and campaign definitions, with the yield scoped to the tested population |

## Bounded claims

What this specification does and does not guarantee, stated so that no row
reads as stronger than its argument. Each item answers an EE-key finding
against head `0b9f16a`; none relaxes a target value.

- **Entropy credit (F2, F3, F5).** Nothing in this document establishes a
  min-entropy bound for the sampled-XOR output. Until open items 8 and 12
  close, H-RAW is an *unmeasured target*, the simulated jitter is an estimate
  of unquantified error, and the credited conditioned entropy is the SP
  800-90B §3.1.5.2 minimum `min(Output_Entropy, 0.999·n_out, h′·n_out)`, where
  `h′` is the **measured** entropy-per-bit estimate of the conditioned
  stream. Multiplying a per-sample figure by 128 requires a joint bound over
  the 128 samples under serial dependence; absent it, no `h_in = H·128`
  credit is claimed, and `h′` is supplied by the SP 800-90B §6 estimators on
  representative conditioned streams (open item 10).
- **Liveness and false alarms (F6).** The `HT-FA` mean intervals apply
  under the healthy-source assumptions in "Health-test parameters". The
  retrip interval also needs conditional probability bounds after a first
  trip. These bounds and the per-ring cutoffs remain open (items 9 and 13).
- **Injection (F7).** The Proposed INJ target applies at the swept points
  and uses the first health-test trip, which gates the conditioned output,
  for the 2048-sample deadline. A second trip during the start-up re-run
  latches `fault`. A balanced, periodic lock can pass RCT, APT and liveness;
  the bench records that negative control's response. A continuous-band
  claim needs additional evidence covering the gaps between sweep points.
- **Throughput and start-up margin (F8).** At 8 MHz, minimum-length
  qualification budgets 1156 clocks (144.5 µs), leaving 44 clocks for
  ring settling and any extra latency within the Proposed 150 µs target.
  At `L = 1076`, qualification plus 128 + 4 clocks already takes 151 µs.
  The Proposed RATE floor of 2.0 Mbit/s requires one word every 128 samples
  with `data_ready` high. Verify settling, reset, crossings and sustained
  handshakes end to end. Report the macro's enable-to-first-word and
  sustained-rate measurements separately from any packaged device's
  setup time, supply rails, host interface or power.
- **Power, area, supply (F9).** `PWR` is recorded as loaded supply current
  with the digital activity stated; `AREA` is read from the *composed* GDS;
  `PDN` is closed by LVS and ERC on routed supplies and body ties, not by a
  P&R response alone.

## Test conditions

What each row is measured on, with what, and what would count as evidence.
"Pre-silicon" evidence is an append-only record under `sim/` or
`verification/`; "silicon" evidence is a record under `measurements/`. A row
whose only evidence can be silicon says so and is not claimed earlier.

| ID | Test condition and external model | Pre-silicon evidence | Silicon evidence | Flag |
|---|---|---|---|---|
| `VDD` | Verify the analog operating box across the full analog grid with the specified ideal supply; check digital timing at the three paired Liberty corners | Analog run manifest covering every tuple and STA reports for the three libraries | operating-life and corner characterization | — |
| `ENT-SRC` | Ring array sized by the law under "Entropy model and sizing law"; rings at non-integer nominal frequency ratios; each ring on its own supply branch from the block rail (no shared segment between rings) | jitter-energy characterization of the delay cell (the `a` constant) and sampler aperture across the full analog grid | — | `GATE` |
| `H-RAW` | Screen the full analog grid at the rated sample clock, characterize the entropy-binding tuple with calibrated transient noise and assess mismatch yield at each selected tuple. Use the [transient-noise trial protocol](#transient-noise-trials) | Validated conditional min-entropy bound from characterized jitter, with the trial records and independence evidence needed by the bound (open items 5, 8 and 12). Record the deterministic runs under INJ as negative controls | SP 800-90B §6 IID/non-IID estimators on the raw tap | `GATE`, `TOOL-GAP` |
| `RAW-TAP` | `f_s,max` computed from the measured `a`, `E_cycle` and sampler resolution at the entropy-binding corner with margin M = 1.5, and published in the characterization report | sizing tool with a `--check` that re-evaluates the inequality over the measured grid | re-derived from measured jitter | `GATE` |
| `H-COND` | Evaluate at the H-RAW binding condition using the behavioural raw model and transient-noise raw streams; ≥ 10⁶ conditioned bits; credited per §3.1.5.2 with `n_in` = 128, `n_out` = `n_w` = 32, and a demonstrated joint min-entropy bound `h_in` over the 128 samples. If that bound supports `h_in = 128 × H`, the `Output_Entropy` term alone limits the credit below the 0.99 target for H < 0.2657 bit/sample (31.00 bit per word, 0.96875 bit/bit, at H = 0.25); the 0.999 cap first binds near H = 0.2928 | SP 800-90B §6.1/§6.2 estimators on the simulated stream (design-stage estimate, labelled as such) | SP 800-90B validation on the conditioned output | — |
| `COND` | RTL checked bit-exact against a normative behavioural model; state cleared at every block boundary; each word is a function of exactly 128 accepted raw samples (DR-0001 §5) | cocotb bench, randomized vectors and the normative known-answer vector | — | — |
| `HT` | Raw RCT and APT run undecimated at full `f_s`; the APT uses non-overlapping 1024-sample windows and trips on the cutoff match. Each ring's RCT uses its synchronized `ring_bit[i]` and its own `H_ring`. Stuck-source first-trip bounds: APT ≤ 2048 samples, RCT ≤ 2 × C_RCT, liveness ≤ 2 × C_LIVE (for that ring, in valid samples at the test input) | Directed cutoff tests for C−1 versus C for all three test types. For the implementation rate check, use fair IID bits and elevated test settings: α = 2⁻²⁰ over ≥ 10⁹ RCT samples, and α = 2⁻¹⁴ over ≥ 10⁶ complete APT windows (about 52 expected trips with the reference-inclusive cutoff 575). Check the RTL trace against the model and compare trip counts with the corresponding model probabilities and confidence intervals. Use the configured analytic cutoffs for the false-alarm budget | health-test counters read over operating life | — |
| `HT-FA` | Arithmetic bound for the **whole block** under the stated healthy-source assumptions (see "Health-test parameters", false-alarm bound): every trip source — the raw RCT, the APT and the N per-ring liveness RCTs — is combined by a union bound, the first-trip interval is `1/(α_block·f_s)` and the retrip probability within the restart window is bounded separately. The two-trip policy is exercised in cocotb with injected single and repeated trips, including a trip on a ring's liveness test while the others run | [DR-0001 reproduction script](decision-records/DR-0001-target-spec.md#reproduction) for the arithmetic; cocotb fault-policy bench | `trip_count` read over operating life | — |
| `TTFV` | Measure from enable or enabled clear through ring settling, synchronization, qualification and first `data_valid` at 8 MHz with `data_ready` high. Use the worst start-up across the analog grid and check the digital path at the three STA corners | Ring start-up transients and cocotb cycle count; arithmetic: qualification length `L` + 128 + 4 sample periods gives 144.5 µs at 8.0 MHz for `L = 1024`, before additional settling | — | — |
| `RATE` | Count accepted words over ≥ 10⁶ sample periods with `data_ready` high at nominal and 8 MHz (40 MHz for stretch); report words/s and bit/s | gate-level simulation of the digital partition; `f_s,max` from RAW-TAP must exceed 8.0 MHz for the floor and cover 40 MHz for stretch for the row to be met | — | `HIGH-RISK`, `GATE` |
| `INJ` | Statistical (the entropy half) with a deterministic fault-latency bound. Ripple source `30 mV × sin(2πf·t)` in series with `VDD`; f on a geometric sweep 10 kHz–200 MHz at ≥ 20 points per decade plus a dense set (±5 %, 21 points) around every `f_osc,i`/m and m·`f_osc,i` for m ≤ 16 and every `f_s`/m, m ≤ 16. At each point: ≥ 8 transient-noise runs at the binding corner | Model H-RAW at every swept point (bound ≥ 0.50), or first trip gating conditioned output within 2048 samples of applied ripple. Zero-noise controls: (a) common-frequency lock, with a stuck raw stream required to trip and a balanced periodic stream's response recorded; (b) one stopped ring while `raw_bit` keeps toggling, required to trip and retrip within the re-run with `fault_src[2]` set, including a directed `C_LIVE = 1076` case; (c) non-integer ring ratios, where the statistical battery must show entropy collapse and the health-test response is recorded | conducted ripple injection on the supply pin | — |
| `PWR` | Average `VDD` current over ≥ 1024 sample periods, all outputs loaded with 50 fF and toggling, `data_ready` high; analog at `mos_tt`/25 °C/1.20 V, typical passive sections, digital at `sg13g2_stdcell_typ_1p20V_25C`. Apply the power bound to the nominal roll-up. Report the analog-grid and three paired digital-corner power envelopes separately | SPICE for the analog partition; gate-level activity-based power for the digital partition; roll-up with both terms labelled | current measurement | — |
| `AREA` | Bounding-box area of the top-level block in the committed GDS, guard ring included, pad ring excluded, read from `klt economy` | `klt economy` on the composed layout | — | — |
| `AREA-EFF` | `klt economy` with `--area-eff-*` bounds from the row, on the same layout; `economy-review` verdict recorded beside the numbers | `klt economy --area-eff-...` report and the review artifact | — | — |
| `IF` | cocotb benches: valid/ready protocol, raw tap available in every state including `fault`, `clear_fault` and `test_req` behaviour; fill and drain the two-word FIFO, check sample admission and oldest-first delivery, and check the [block fault trace](#block-fault-acceptance-trace), including separate ready-consumer restart edges for both controls. Separately trip with a partial CRC block and check flushing and fresh-only output after recovery. Check synchronization of the N + 1 partition crossings (`raw_bit` and each `ring_bit[i]`); STA on the three liberty corners with the stated loads | protocol benches; `klt sta` across the three corners | — | — |
| `PDN` | The three reads of `flow/README.md` on the routed digital partition; every `klt place-and-route` request carries a `power` block | `klt place-and-route`, `klt lvs` (`reference.form: gate-level-verilog`), `klt erc` reports | — | `GATE` (routed connectivity and body-tie evidence — see "Power delivery") |
| `CORNERS` | Audit each row against its test condition above. Reconcile the full analog tuple manifest, three paired STA reports and the selected and omitted mismatch tuples with the campaign definitions | Per-model process and local-mismatch controls, row-linked functional and layout reports, sweep envelopes, pointwise yield and [transient-noise trial records](#transient-noise-trials) | corner and operating-life characterization | `TOOL-GAP` (transient-noise replay and independence) |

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
- In the DLL bench, the switched deck with the injected equivalent gave
  about 0.60 times the timing spread predicted from static calibration.
  The ratio describes that simulation. The TRNG ring cell needs its own
  switched-deck calibration.
- Flicker is excluded because ngspice's transient noise underestimates 1/f.
  Omitting flicker can bias the estimate downward, while using a static
  equivalent for a switching stage can bias it upward. The net error is
  unquantified for the SG13G2 ring cell. Measure and bound it on that cell
  before using simulated jitter for entropy acceptance (open item 12).

#### Transient-noise trials

At each binding point, run at least eight fresh ngspice processes with
mismatch disabled. For the ngspice-47 WaGauss build, the working assumption
is that each process reruns the default generator initialization from its
process ID. Distinct waveforms help detect accidental replay, and cross-run
statistical independence remains unverified.

For each run, record the run ID, design revision, deck hash, PDK revision,
complete analog tuple (including passive sections), sample clock, simulator
build, runner version, noise-source settings, and the resulting waveform
and jitter statistics. Preserve the process ID and runner's source-specific
reproducibility note when available, alongside the simulator log.
Report the run count and the unresolved replay and independence limitations
with any aggregate. Treat this campaign as characterization until open
item 5 closes.

[klayout-tools PR #5876](https://github.com/2AMLogic/klayout-tools/pull/5876)
closed #5772 by reporting source-specific reproducibility and allowing
seeded `trrandom`. The chosen `trnoise` path still has no exposed,
replayable seed. Replay the `agauss` mismatch draws using their separately
recorded seeds and the [harness seeding procedure](../sim/harness/README.md#seeding-mismatch-and-monte-carlo-draws).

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

**Status of this expression: a planning estimate, not a bound.** Three
defects keep it from setting an acceptance decision:

- It is not a bound at low Q. At `Q = 0` — a deterministic ring with a known
  initial state — it returns `1 − 4/(π²·ln 2) = 0.4153 bit/sample`, although
  the min-entropy of such a source is 0. Baudet et al. (Corollary 1,
  equations 13–14) give an *average conditional Shannon* entropy and retain
  an asymptotic remainder; dropping the remainder and reading the result as
  a conditional min-entropy floor is not justified for small `Q`, which is
  the regime the sizing law targets (L, Baudet et al., J. Cryptology 24,
  pp. 403–405).
- It describes one sampled ring. Summing `Q_i` for rings that are sampled
  *separately* and XOR-combined is a statement about summed phases, not about
  the XOR of separately sampled bits. For independent bits the XOR bias obeys
  `E[(−1)^XOR] = ∏ E[(−1)^bit_i]`; whether that product yields the claimed
  entropy, with dependence between rings (shared supply, injection) and sample
  history accounted for, is not derived here.
- The no-"piling-up" reading (gf180-trng, S, DR-0007 §2) keeps the
  single-ring expression unchanged with `Q_array`; that choice is
  conservative about the XOR but inherits both defects above.

Consequences, binding on every number below that derives from the expression:
`Q_H₀`, the sizing law's threshold, `f_s,max` and the rate table in DR-0001
are **planning estimates**. The H-RAW **acceptance decision stays open** until
a conditional min-entropy bound valid at low `Q` and for the sampled-XOR
topology is derived (or cited) and recorded — open item 8 — and the sizing
law is re-evaluated against it. The H-RAW *target* (≥ 0.50 bit/sample) is not
changed by this.

For planning only: `H = 0.5` corresponds to `Q_H₀ = 3.96 × 10⁻³` and
`H = 0.75` to `2.15 × 10⁻²` under the expression above.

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
   of the chosen sampler cell. The baseline uses a custom cell. Measure
   paired setup and hold at the same data and clock slews over the relevant
   corners, then apply the half-period criterion at the intended ring
   period. The suitability of the library flip-flop `sg13g2_dfrbp_1` remains
   open pending equivalent paired timing evidence.
3. **Injection tolerance.** N ≥ 2 with deliberately non-integer nominal
   frequency ratios, each ring on its own supply branch — the XOR-combined
   ring-array family whose injection tolerance Sunar–Martin–Stinson analyzed
   (L); SP 800-90B §3.1.6 counts sampled, XOR-combined rings as one noise
   source.

`f_s,max` — the RAW-TAP ceiling — is the largest `1/T_s` at which constraint
1 holds with M = 1.5 at the entropy-binding corner. Until open item 8 closes,
the threshold `Q_H₀` it uses is a planning estimate, so `f_s,max` and the
rate table derived from it in DR-0001 are planning estimates too. It is a ceiling on what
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
H so that a change of H is an edit to one parameter, not a redesign.
The [verification model](../verification/health_model.py) derives the
cutoffs from H, α and W. The [smoke runner](../verification/smoke.py)
uses those formulas to validate the fixture. Use the same formulas for
the `HT` acceptance checks. Until measurements are available, derive the
cutoffs from the H-RAW floor, **H₀ = 0.5 bit/sample**. If the measured
worst-corner H differs, record the recomputed cutoffs and use values that
the measured H supports.

- **RCT**: `C_RCT = 1 + ⌈(−log₂ α) / H⌉`.
- **APT**, binary source, window `W = 1024`: the reference counts as
  match one. For IID bits with maximum symbol probability `p = 2^(−H)`,
  the match count conditional on the reference is bounded by
  `1 + Binomial(W − 1, p)`. Use the smallest `C_APT ≤ W` whose tail
  `Pr(1 + Binomial(W − 1, p) ≥ C_APT)` is at most α. The standard's
  spreadsheet recipe uses `Binomial(W, p)`; DR-0001 reproduces that
  recipe separately and checks its achieved trip probability.
- **α**: the row's bound is α ≤ 2⁻³⁰ per evaluation, per test. The block
  runs N + 1 per-sample tests (the raw RCT and N liveness RCTs) and one APT
  per window, any of which gates the output, so the **block** budget is
  2⁻⁴⁰ (the top of the band SP 800-90B §4.3 recommends, 2⁻²⁰ to 2⁻⁴⁰; the
  value gf180-trng ratified and sky130-trng adopted *for its single raw
  stream*). The **per-test design point is 2⁻⁴³**, which keeps the block
  inside 2⁻⁴⁰ for N ≤ 6 (see the false-alarm bound below). A test's
  worst-case false-alarm rate is α per sample for an RCT, 134 s apart at
  2⁻³⁰ and 8 MHz.

Cutoffs at the design-point H₀ = 0.5, and at the stretch:

| α | H = 0.50: C_RCT / C_APT | H = 0.75: C_RCT / C_APT | H = 1.00: C_RCT / C_APT |
|---|---|---|---|
| 2⁻³⁰ (bound) | 61 / 810 | 41 / 703 | 31 / 609 |
| 2⁻⁴⁰ (single-stream budget) | 81 / 824 | 55 / 719 | 41 / 626 |
| 2⁻⁴³ (per-test design point) | **87 / 828** | 59 / 723 | 44 / 630 |

At H = 1 and α = 2⁻⁴⁰ the spreadsheet recipe gives 625, with an
actual trip probability of ≈ 1.125 α. Cutoff 626 gives ≈ 0.713 α.
At H₀ = 0.5 the design-point cutoff 828 gives a tail bound of ≈ 0.710 α.

**False-alarm model for the block.** The Proposed intervals assume a
healthy raw source and healthy per-ring sources at the entropies used for
their cutoffs. Each RCT needs a bound on run probability given the available
sample history; the APT needs the corresponding match bound given its
reference. Using those per-test bounds, the union bound on the mean
first-trip rate per sample across complete windows is

```
α_block ≤ (N + 1)·α_test + α_test / W          (RCT + N liveness; APT per window)
```

At α_test = 2⁻⁴³ and N = 6 this is 7.96 × 10⁻¹³. At 8.0 MHz it models
a mean first-trip interval of at least 1.82 days. With the RCT and APT states cleared at
the start of a re-run of length `L`, there are at most
`(N + 1)·L + ceil(L/W)` candidate tests, counting a partial APT window
that can trip early. The conditional retrip probability is bounded by that
count times α_test **if** the same per-test bounds hold after conditioning on
the first trip and the restart history. At `L = 1024` this gives
≈ 8.15 × 10⁻¹⁰ and a modelled mean false-latch interval of ≈ 6.1 × 10⁶ years.
Recompute with the configured `L`. Evidence for the healthy-source and
conditional restart assumptions remains open. The implementation rate
check exercises elevated cutoffs and probabilities.

**Degeneracy floor.** `C_APT` cannot exceed W. At 2⁻⁴⁰ it reaches 1024 at
H = 0.04 and no valid cutoff exists at H ≤ 0.03; at the per-test design
point 2⁻⁴³ no valid cutoff exists at H ≤ 0.04 (C_APT = 1023 at H = 0.05): the
APT can never trip and the block would carry a health test that is
structurally unable to fail. This parameterization is meaningful only for
H ≳ 0.06. If the measured H
lands below that, the response is structural (decimation ahead of the tests,
a larger W, or fixing the source) by superseding record — never a lower row
of the table.

**Start-up and failure policy** (SP 800-90B §4.3 items 2 and 6):

1. Start-up requires `L = max(W, C_RCT, max_i C_LIVE[i])` consecutive
   trip-free valid samples with all tests active. Use
   `C_LIVE[i] = 1 + ceil(−log₂(α_test)/H_ring[i])` for each ring. Clear
   the raw RCT, APT and per-ring RCT histories at the start of qualification.
   Keep them running when qualification passes. The start-up test runs after
   `enable`, after `clear_fault` and on an accepted `test_req`.
2. A first trip of the raw RCT, APT or any liveness RCT gates conditioned
   output, flushes the conditioned path, increments `trip_count` once
   and re-runs start-up from the next valid sample with fresh counters.
   A trip on any of the `L` re-run samples, including the last, latches
   `fault` and the triggering `fault_src` bit or bits before output can
   be requalified. At H_ring = 0.04 and α_test = 2⁻⁴³, a permanently
   stopped ring retrips on re-run sample 1076. Test a stopped ring on
   the last re-run sample as well as recovery after a single transient.
3. The latched conditioned path reopens only after `clear_fault` and
   a passing start-up test. `test_req` starts a new qualification while
   enabled and neither latched nor in a trip-triggered re-run. A trip during qualification or
   normal operation takes priority over a coincident `clear_fault` or `test_req`. The raw
   tap continues in all enabled states, including start-up, re-run and `fault`.

### Block fault acceptance trace

Start with `data_ready = 0`. Drive `enable = 0` and `clear_fault = 1`
through a rising edge. Observe `trip_count = 0`, clear fault flags and
`data_valid = 0`. Release `clear_fault`, assert `enable` and supply `L`
healthy valid samples for qualification. Keep supplying healthy samples until
two 128-sample blocks have been accepted and both words enqueued. Check
`data_valid = 1` with the FIFO full. Drive the first trip
with the raw RCT while stalling the FIFO. During the re-run, resume a
healthy raw stream and drive the retrip on a per-ring liveness RCT. Repeat
from initialization with `data_ready` rising for the first-trip edge to
check same-edge transfer suppression.

| Rising edge | Conditioned path | `fault` | `fault_src[2:0]` | `trip_count` |
|---|---|---|---|---|
| First trip (raw RCT) | `data_valid = 0` for the edge, no transfer, both queued words invalidated and CRC state cleared | 0 | `000` | 1 |
| Valid samples in the re-run before a retrip | `data_valid = 0`, no transfer even with `data_ready = 1` | 0 | `000` | 1 |
| Retrip (per-ring liveness RCT) within the `L` valid re-run samples, including the last-sample case | `data_valid = 0`, no transfer or requalification | 1 | `100` | 1 |

Check the raw tap on every enabled valid sample. After the retrip, disable
for a rising edge and check that the latched flags and count of one persist.
Re-enable and pulse `clear_fault` for a rising edge: the flags clear, the
count stays at one and qualification restarts. Repeat the disabled clear
edge and observe `trip_count = 0`. In a separate run without a
retrip, let qualification finish and check that the first available word
comes from 128 fresh accepted samples. The single-trip
[`HealthMonitor` smoke fixture](../verification/README.md#the-fixture)
checks RCT/APT timing. The block bench checks this FIFO and fault trace.

Exercise the two host-requested restarts in separate runs. For each, start
enabled and qualified with healthy samples, `data_ready = 0`, one known
word queued and `data_valid = 1`. Before the next rising edge, raise
`data_ready` and assert only the indicated control. Count words received
from the values at the consumer pins on the edge, then check the FIFO.

| Control sampled on rising edge | Consumer on that edge | Conditioned path immediately after edge |
|---|---|---|
| Accepted `test_req = 1` | `data_ready = 1`, `data_valid = 0`, zero transfers | FIFO empty, no slot reserved, CRC cleared, qualification pending |
| Enabled `clear_fault = 1` | `data_ready = 1`, `data_valid = 0`, zero transfers | FIFO empty, no slot reserved, CRC cleared, qualification pending |

Release the control and keep `data_ready = 1`. In both runs check that
`trip_count` is unchanged and that no transfer occurs during the `L` valid
qualification samples. Use a fresh 128-sample block whose expected CRC
differs from the flushed word. Check that its CRC is the first word received.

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

Follow the three-read procedure in [`flow/README.md`](../flow/README.md)
on the same routed digital revision. The pinned `sg13g2_stdcell` flow
reports `power.pdn: true`, `power.tapless: true` and
`power.tapcell_master: null`. Gate-level LVS must match signals and power;
routed-layout ERC must show actual well/substrate ties to the intended
supplies, one electrical island per supply and no shorts between them.

In the pinned PDK, cell rails run horizontally on Metal1. The documented
SG13G2 PDN uses vertical TopMetal1 and horizontal TopMetal2 straps. The
84-macro library has no separate tap or endcap master. Inspect the cell GDS
for well/substrate tie geometry and demonstrate the tie paths in routed ERC.
If needed ties are absent, supply verified tie structures before closing
the row.

## Evidence rules

- **Append-only.** A re-run is a new record; a result is superseded by a later
  record that says why, never by deletion.
- **Identify the evidence for each claim.** Record the applicable analog
  tuple, digital timing corner, functional test or layout revision from
  the row's test condition. Label the nominal power result and its
  characterization envelopes separately.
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
   chosen delay cell across the full analog grid.
2. **Sampler aperture `A_s`** for the custom sampler cell — unmeasured. Gate
   for the ring period and therefore N.
3. **Entropy-binding corner** — expected `mos_ss` / +125 °C / 1.08 V, by
   sibling precedent (gf180-trng DR-0015 found it there) and by a first-order
   reading of the law: ring current and `V³` fall at the hot, slow,
   low-voltage point faster than `k_B·T` rises. Confirmed or moved by the
   campaign.
4. **Routed body ties and supply isolation** — unverified. Gate for PDN
   on the pinned tapless library.
5. **Transient-noise replay and independence** — open for the selected
   `trnoise` source after klayout-tools PR #5876. To close, document how the
   simulator generates separate trial streams and the basis for treating
   them as independent, record each effective seed or replay key, and
   reproduce the noise waveform with it on the recorded deck and tool
   build. Until then, report fresh-process trials as characterization with
   the limitations under [Transient-noise trials](#transient-noise-trials).
6. **PDK pin.** This document reads IHP-Open-PDK release v0.3.0, commit
   [`5cccb161`](https://github.com/IHP-GmbH/IHP-Open-PDK/commit/5cccb161f7492697cfa52eb14dc03beb00bdca9e),
   the release the fleet's PDK bootstrap pins and sanity-checks. A later
   release exists (v.0.4.0, published 2026-11-19). A pin bump re-reads every
   (P) row before anything else is rebuilt on it.
7. **Vetted conditioner cost.** The H-COND stretch needs a costed estimate of
   a serialized AES-CBC-MAC or SHA-3 conditioner in `sg13g2_stdcell`. The
   only fleet figure is gf180-trng's (88–124 % of its block budget at 3.3 V);
   this library's gate is smaller, so the answer may differ.
   A synthesized AES-CBC-MAC estimate is in
   [`flow/conditioner-study/`](../flow/conditioner-study/README.md) (issue
   #82): the smaller core built is 4,765 GE, 124 % of the `AREA` bound by
   itself when placed at 0.70, and misses the `RATE` floor; the one that meets
   it at an assumed 4:1 compression is 8,152 GE (211 %). For full-entropy
   credit that ratio needs a block bound of at least 0.375 bit/sample, which is
   not shown. Published serialized AES-128 sizes (2,400–3,400 GE)
   would not fit the digital sizing guide either; whether they would fit
   `AREA` is not settled by a digital-cells-only figure. Rate constrains the
   item as well as area. The item stays open, and the stretch goal unchanged,
   until a decision record closes or restates it.
8. **Conditional min-entropy bound for the sampled-XOR topology** — not
   derived. The Baudet-form expression of "Jitter to phase, phase to
   entropy" returns 0.4153 bit/sample at `Q = 0` and is not a min-entropy
   bound for the XOR of separately sampled rings. Gate for the H-RAW verdict,
   `Q_H₀`, `f_s,max` and the rate table. Closed by a derivation or citation
   valid at low `Q`, with ring dependence and sample history accounted for,
   recorded by a superseding or amending record.
9. **Per-ring min-entropy `H_ring`** — unmeasured. Gate for `C_LIVE`, the
   liveness detection latency, qualification length, TTFV budget and
   liveness term of the false-alarm model.
10. **Block entropy bound and `h′` for the conditioned output (F5)** — not
    derived or measured. Gate for H-COND and the non-vetted credit rule.
11. **Ring startup, CRC reset, crossings and sustained handshakes end to end
    (F8)** — unverified. Gate for TTFV, RATE and IF margin.
12. **Calibration error of the switched-cell noise equivalent (F3, F4)** —
    unmeasured. Gate for any use of simulated jitter as a bound.
13. **Conditional run probabilities given a trip, per ring and restart state
    (F6)** and **coverage of locked, balanced periodic states between sweep
    points (F7)** — not argued. Gate for the HT-FA latch interval and any
    continuous-band INJ claim.

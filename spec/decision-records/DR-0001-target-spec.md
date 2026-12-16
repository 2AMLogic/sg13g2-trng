---
dr: DR-0001-target-spec
title: Ratify the sg13g2-trng target specification — entropy-source topology, physical entropy model, conditioner, health tests, rate/power/area bounds, PDK choices and corner matrix
status: RATIFIED (architecture and verification scope); performance rows PROPOSED
date: 2026-12-15
deciders: Ratification route — independent non-author EE review and market review against the ratifying PR head, then operator ratification (`2am/ratification`). Drafted by the Builder agent on issue #1.
supersedes: n/a (this is the first decision record; it replaces the README's DRAFT target table)
superseded_by: n/a
related: "issue #1 (origin), #2 (T1 item 10 manifest and CI), #3 (simulation and verification harness bootstrap), #4 (gap-to-T1); spec/target-spec.md (the row table this record argues); README.md (the same rows, verbatim)"
---

# DR-0001: Ratify the sg13g2-trng target specification

## Status

- 2026-12-15: Drafted as `proposed` by the Builder on issue #1.
- 2026-12-15: **`RATIFIED`** set in the ratifying PR head before any review
  was requested, as `CLAUDE.md` directs ("push the status change in the
  ratifying PR before requesting any review"). The status is a statement
  about that PR: it becomes binding when the PR merges, which requires a
  separate non-author EE review, a separate non-author market review, both
  recorded against this head, and a green `2am/ratification`. A new push
  restarts both reviews.
- 2026-12-15: **Revision after Judge review** (head `f451976` → next head).
  Changes: (1) the Baudet-form entropy expression and everything derived from
  it (`Q_H₀`, `f_s,max`, the first-cut rate table) are relabelled *planning
  estimates* and the H-RAW acceptance decision is left open (§2, §3, spec open
  item 8); (2) the conditioner accounting is corrected (§5) and the
  reproduction script fixed; (3) per-ring samples cross the partition and the
  liveness cutoff comes from `H_ring` (§1, §6); (4) the false-alarm bound
  covers every trip source and the restart window, so the per-test design
  point moves from 2⁻⁴⁰ to 2⁻⁴³ inside a 2⁻⁴⁰ block budget (§6); (5) the
  mismatch campaign gets a corner-selection rule and a pass criterion (§10);
  (6) two arithmetic slips are corrected (§3 raw-clock floor; first-cut
  sizing stretch factor). No target value was relaxed; the reviews recorded
  against the earlier head do not carry over.
- 2026-12-16: **Revision after EE-key review of `0b9f16a` and operator
  ruling** (`r43-r02`, option a: ratify architecture + verification scope,
  keep performance rows Proposed). This is a **partial ratification**. Seven
  rows (`VDD`, `ENT-SRC` topology, `COND`, `HT` structure, `IF`, `PDN`,
  `CORNERS`) are `RATIFIED (scope)`; ten (`H-RAW`, `RAW-TAP`, `H-COND`,
  `HT-FA`, `TTFV`, `RATE`, `INJ`, `PWR`, `AREA`, `AREA-EFF`) stay `PROPOSED`
  until revision-linked DUT benches exist. The mismatch yield is scoped to
  the tested population, the thermal/flicker "lower bound" inference is
  removed, the entropy, false-alarm and injection guarantees are bounded
  (spec "Bounded claims"), and open items 10–13 are added. No target value
  was relaxed. The reviews recorded against `0b9f16a` do not carry over; both
  the EE and market reviews are repeated on the new head.
- 2026-12-16: **Revision after Judge, EE-key and market-key reviews of
  `4e5d5c71`.** §5 defines the CRC serial function and known-answer
  vector. §6 and the spec define qualification length and trip recovery, the
  reference-inclusive APT cutoff and observable rate checks. The spec
  defines FIFO admission and flushing, bounds the Proposed INJ target to
  swept points and first-trip gating, and specifies pointwise mismatch
  reporting and the tapless PDN evidence path. The seven scope rows and ten
  Proposed performance rows retain their status.
- 2026-12-16: **Revision after Judge and EE-key reviews of `f41f1d12`.**
  §2 states the switched-cell calibration gate, §3 records the custom
  sampler choice and paired timing measurement, §6 links the block-level
  fault trace, and §10 defines what the fresh-process noise trials support.
- 2026-12-16: **Revision after EE review of `84c3dbd5`.** §6 defines
  diagnostic initialization with the existing pins. §10 defines passive
  settings for mismatch selection and the evidence required for each row.
- 2026-12-16: **Revision after Judge review of `e0cb665`.** §10 requires
  local passive mismatch draws at the selected passive process settings.
- 2026-12-16: **Revision after Judge review of `0755222`.** §6 defines
  the transfer count on a host-requested restart. §10 aligns the recording
  gate with the specified 45-point analog grid.
- 2026-12-16: **Revision after Judge and EE reviews of `0728a2d`.** §9
  limits intentional capacitors to the modeled MIM devices. §10 requires
  independent checks of passive process selection and local mismatch.
- What is ratified is the **architecture and verification scope** — the rows
  listed as `RATIFIED (scope)` in
  [`spec/target-spec.md`](../target-spec.md) "Row status". The ten
  performance rows are **Proposed**, not binding. **No row is ratified as
  met.** Nothing of this block exists to measure.

## Context

The repository opened with a README target table marked `DRAFT — engineering
to ratify, see issue #1`: eight rows carrying the operator's numbers for a
1.2 V `sg13_lv` true random number generator — supply, raw and conditioned
min-entropy, health tests, conditioned throughput, supply-ripple resilience,
power, area. Issue #1 asks for a target specification in `spec/` ratified
through a decision record, and sets the route: research public literature,
datasheets and the open-PDK constraints first, then draft evidence-backed
min/typ/max rows.

Two facts shaped how that was done.

**The fleet has built this block twice, and both times the rate row fell.**
gf180-trng ratified a raw rate of > 1 Mbit/s on 2026-07-31 and moved it to
> 2 kbit/s once it had measured its own ring jitter; sky130-trng started from
the same draft row and settled at 50 kbit/s behind a measured ceiling of its
XOR combiner. Both missed their area rows by 2.5–3.5×. A target spec for a
third PDK that ignored that history would be a draft with a ratification
date on it.

**Nothing has been measured on this PDK for this block.** There is no
schematic, no testbench and no layout. The jitter-energy constant that
governs the rate row has never been measured on SG13G2. This record
therefore separates, everywhere it can, what was read (the PDK, the
standard, the siblings' committed evidence) from what was chosen (the
engineering targets), and it flags every row whose attainability turns on a
measurement that does not exist yet.

The research behind this record was done against the sources themselves, not
from memory: the PDK files at a pinned commit, the text of NIST SP 800-90B,
the public documentation of one open-source entropy-source block, and the
Crossref records of the papers cited. Each source class is labelled (P), (S)
or (L); (E) marks an engineering target chosen here. Where a number is
arithmetic on other numbers it is labelled derived and a reproduction script
is included.

## Decision

We ratify the architecture and verification scope of `spec/target-spec.md`
(the seven rows marked `RATIFIED (scope)`), keep its ten performance rows
**Proposed**, and we settle the design decisions that stand behind them as follows.

### 1. Entropy source: sample each ring, then XOR

The noise source is **N free-running, series-starved ring oscillators of
`sg13_lv` inverters at deliberately non-integer nominal frequency ratios,
each ring sampled by its own sampler cell on the common sample clock, the N
sampled bits XOR-combined into the single raw bit**. N is not fixed here; it
is set by the sizing law of §3 once the SG13G2 jitter-energy constant is
measured. A metastability tap on the ring core is the stretch item, scoped
exactly as both siblings scoped it: a secondary tap layered on the ring
core, never a free-standing source.

It belongs to the XOR-combined ring-array family whose tolerance to active
attacks Sunar, Martin and Stinson analyzed (L) — their arrangement, as both
siblings' records describe it, XORs the ring outputs ahead of one sampler —
and it is the form SP 800-90B §3.1.6 names when it explains that multiple
copies of one physical source count as one noise source ("a source with
eight ring oscillators, where the samples bits are XORed together").

**This departs from both siblings, deliberately.** gf180-trng (DR-0007 §1)
and sky130-trng XOR the ring outputs *ahead of* one sampler, to keep the raw
tap a single analog node. The cost was measured in both: sky130-trng found
the combining gate's bandwidth binding before the entropy law: the combiner
admits at most `N ≤ floor(T₀/(2·w_90))` rings (loaded ring period over twice
the 90 % pulse width), while the entropy law needs a minimum `N` that grows as
the sample period shortens, and the two limits cross at about 78 kbit/s
(DR-0003); gf180-trng
measured its XOR tree at 44–56 % of the entropy source's whole active power
at N = 4 (DR-0010 §3). Both effects scale with ring speed, and a 1.2 V
`sg13_lv` ring is expected to be faster than either sibling's (unmeasured).
Sampling first removes the
analog combiner from the entropy path, gives every ring its own digitized bit
(which gf180-trng later added anyway for its liveness monitor, DR-0016), and
keeps the sizing law's *form*: XOR-combining N independently sampled bits is
planned with the single-ring expression and the variances summed. That is a
planning convention, not a bound — for independent bits the XOR bias is the
product of the individual biases, and the conditional min-entropy of the
sampled XOR with dependence and history accounted for is an open derivation
(spec open item 8). The partition is crossed by N + 1 bits per sample (the XOR
and each ring's sampled bit) so per-ring liveness sees every ring.

### 2. Physical entropy model

The issue asks for an explicit stochastic model linking SPICE noise
parameters to raw min-entropy. The chain, each link labelled by its source:

1. **Device noise.** `sg13_lv` cards are PSP 103.6 with channel thermal
   noise set by `fnto` and flicker by `nfalw`, `nfblw`, `nfclw`, `efo` (P).
2. **Noise to timing jitter.** ngspice's transient engine contributes no
   device noise for these models; `.noise` does. The timing jitter is the
   `.noise` output-referred band integral at the operating point divided by
   the slew, delivered in a transient by a shunt-current `trnoise` source
   calibrated on the deck that runs (S — sg13g2-dll record 0014, adopted
   unchanged including its caveats).
3. **Jitter to phase.** White accumulation: `σ²_acc(t) = κ²·t`, hence
   `Q₁ = σ₁²·T_s/T₀³` per ring at sample period `T_s` (S — gf180-trng
   DR-0007; accumulation exponent measured 0.47–0.50 there).
4. **Phase to min-entropy.** Baudet, Lubicz, Micolod and Tassiaux:
   `H ≥ 1 − (4/(π²·ln 2))·exp(−4π²·Q)` (L, as quoted by gf180-trng DR-0007).
   `H = 0.5` needs `Q = 3.96 × 10⁻³` **under this expression, which is a
   planning estimate**: at `Q = 0` it returns 0.4153 bit/sample for a
   deterministic ring (Baudet et al., Corollary 1, eqs. 13–14, give an average
   conditional *Shannon* entropy with an asymptotic remainder this expression
   drops), so it is not a conditional min-entropy bound at low `Q`. Lubicz and Fischer's 2024 algorithms
   (L) make the same journey from jitter statistics to an entropy-rate lower
   bound and onward through a conditioner; they are the reference for the
   later refinement of this model, not a number taken today.
5. **Array.** `Q_array = Σ Q_i` is the planning convention for XOR-combined,
   separately sampled rings; it is not derived as a min-entropy bound of the
   XOR. H-RAW acceptance stays open until it is.

The transient estimate omits flicker, and static calibration can
overpredict switched-stage jitter. The net error on the SG13G2 ring cell
is unquantified. H-RAW acceptance requires a measured calibration error
bound on that switching cell and a validated conditional min-entropy
bound for the sampled XOR, including at low `Q` (spec open items 8 and 12).
Record the health tests' response in the deterministic zero-noise and
locked-oscillator negative controls.

### 3. Sizing law and the sample-clock window

The array is sized so that, at the entropy-binding corner and at the rated
sample clock, `Q_array ≥ M·Q_H₀` with `Q_H₀ = 3.96 × 10⁻³` and `M = 1.5`
(S — gf180-trng DR-0007 §2, adopted as written; **a planning threshold**
until a low-`Q` conditional min-entropy bound replaces it — spec open item 8). In its measured form
(S — gf180-trng DR-0010, equation `(★)`):

```
Q_array = a · k_B · T · T_s · P_rings / E_cycle²
```

with `a` the jitter-energy constant (`κ²·P_ring = a·k_B·T`), `P_rings` the
total ring power and `E_cycle` the energy switched per ring cycle. The
sizing law applies alongside the sampler resolution criterion and the
injection constraints (N ≥ 2, non-integer ratios, separate supply branches).
The baseline uses a custom sampler. Its ring period must satisfy
`T₀ ≥ 2 · A_s · margin`, with `A_s` derived from paired setup and hold
measurements at the same data and clock slews over the relevant corners.
The suitability of the library flip-flop remains open pending equivalent
paired timing evidence.

The raw sample rate is therefore a **window**, not a point:
`8.0 MHz ≤ f_s ≤ f_s,max`. The floor is the conditioned RATE row multiplied
by K (2.0 Mbit/s × 4 = 8.0 MHz; conditioned rate = `f_s` ÷ K). The
ceiling is the largest `f_s` at which the law holds with M = 1.5 at the
binding corner; it is computed from measurement, published with the
characterization, and is a ceiling on what an integrator may clock — above
it the raw min-entropy floor is void.

### 4. Raw tap and sampler clock

The raw tap is the XOR of the sampled ring bits, one bit per sample clock,
before any conditioning, and it is **never gated** — it keeps producing in
every state including `fault`. Both health tests observe it. The sampler
clock is a fixed external clock; the block contains no oscillator other than
the entropy rings. gf180-trng ratified the same two decisions (DR-0001 and
DR-0012-sampler), sky130-trng adopted them (DR-0004); both are kept.

### 5. Conditioner and output-entropy accounting

**32-bit CRC-32 LFSR compressor (Galois, polynomial `0xEDB88320`, state
cleared to zero at every block boundary), K = 4: 128 raw samples in, one
32-bit word out.** One output word is a function of exactly 128 raw samples
and of no earlier sample. K is a parameter; K = 8 is the fallback if the
measured raw-stream correlation needs the extra margin.

**Normative serial model.** Start each block with unsigned 32-bit state
`s = 0`. For each admitted raw bit `b` in acquisition order, oldest first,
apply the following recurrence with a logical right shift:

```text
feedback = (s & 1) ^ b
s = (s >> 1) ^ (0xEDB88320 if feedback else 0)
```

After updating on sample 128, drive `data[i] = (s >> i) & 1` for i = 0…31
when that word reaches the FIFO head. There is no final XOR or bit
reversal. The known-answer block consists of octets `00 01 … 0F` with
each octet presented least-significant bit first. Its word is
`0x2275A9DD`. The conditioner follows the spec's FIFO admission and
restart rules.

The H-COND row is credited per SP 800-90B §3.1.5.2 (L): for a non-vetted
conditioner `h_out = min(Output_Entropy(n_in, n_out, n_w, h_in), 0.999·n_out,
h′·n_out)`. For the arithmetic illustration, assume a joint block entropy
bound `h_in = H × 128` with `n_in = 128` and `n_out = n_w = 32`. SP 800-90B
§3.1.5.1.2 gives `n = min(n_out, n_w)`, `a = 2^(n_in − n)`,
`ψ = a·P_low + P_high` and `ω = (a + √(2·n·a·ln 2))·P_low`, with
`P_high = 2^(−h_in)`, `P_low = (1 − P_high)/(2^n_in − 1)` and
`Output_Entropy = −log₂ max(ψ, ω)`. The `ψ` term sets the result for this
configuration: 32.00 bit at H = 0.5, 31.98 at H = 0.30, **31.00 bit per word
(0.96875 bit/bit) at H = 0.25**. The 0.99 bit/bit target (31.68 bit) is met by
the `Output_Entropy` term only for H ≥ 0.2657, and the 0.999 cap (31.968 bit)
first binds near H = 0.2928 — not at 0.24975, which an earlier draft of this
record stated from a script that omitted the square root in `ω` and took the
exponent of `a` from `n_out`. `ω` determines the result only where `a` is
small against its square-root term (e.g. `n_in = 40`, `n = 32`, H = 1.0,
where `ω` exceeds `ψ`); the reproduction script checks both regimes and the
crossovers. Above the crossover, what binds is the 0.999 cap and `h′`, the
min-entropy per bit measured on the conditioned output. The Proposed
0.99 bit/bit target corresponds to 31.68 credited bits per word. It
requires a demonstrated joint bound over the 128 samples and a measured
`h′ ≥ 0.99`. A per-bit raw estimate alone cannot establish the joint bound.
For seed collection, count accepted words using the assessed min-entropy per word
conditioned on preceding outputs. If the assessment guarantees at least
`h_word > 0` bits per word for every such history, a seed requiring `b` bits of
entropy needs at least `ceil(b / h_word)` words. The Proposed 31.68-bit
figure still needs that assessment.
Full-entropy credit is reserved for the vetted stretch, subject to evidence.

### 6. Health tests: parameters and failure policy

Both approved tests on the raw stream, before conditioning, at full sample
rate, undecimated; APT window W = 1024 (binary source). Cutoffs are formulas
in the assessed min-entropy H, computed by a tool, never hard-coded:

- RCT: `C_RCT = 1 + ⌈(−log₂ α)/H⌉` (SP 800-90B §4.4.1).
- APT: use the reference-inclusive count, bounded under IID by
  `1 + Binomial(W − 1, 2^(−H))`. Choose the smallest reachable cutoff
  whose tail is at most α. The reproduction script also runs the standard's
  separate `Binomial(W, 2^(−H))` spreadsheet recipe (§4.4.2 footnote 10).
  At H = 1 and α = 2⁻⁴⁰, the spreadsheet cutoff 625 exceeds the
  implementation budget (≈ 1.125 α); cutoff 626 meets it (≈ 0.713 α).
  [The verification model](../../verification/health_model.py) derives this
  reference-inclusive cutoff for fixture validation.

The Proposed per-test bound is α ≤ 2⁻³⁰ per evaluation. The block budget
is 2⁻⁴⁰ and the per-test design point is 2⁻⁴³. At H₀ = 0.5 the design
cutoffs remain `C_RCT = 87` and `C_APT = 828`. The block accounts for
the raw RCT, N liveness RCTs and one APT per window. At N = 6 the union
bound on mean first-trip rate per sample is ≈ 7.96 × 10⁻¹³, conditional
on the healthy-source assumptions in the spec. The APT rate check uses
complete windows, at a separate elevated α from the RCT.

**Failure policy.** Gate output and flush the FIFO and CRC on the first
trip, including under backpressure. Re-run start-up with fresh RCT/APT histories
for `L = max(W, C_RCT, max_i C_LIVE[i])` valid samples. A second trip on
or before sample `L` latches `fault`. Each liveness cutoff comes from
its own ring's `H_ring`. At `H_ring = 0.04` and α_test = 2⁻⁴³, the ring
cutoff is 1076 and a permanently stopped ring retrips on sample 1076 of
the re-run. The same length rule applies to initial and on-demand
qualification. The raw tap remains active while enabled.

The saturating 16-bit `trip_count` spans enable cycles and fault recovery
so the host can read the accumulated first trips. A rising clock edge with
`enable = 0` and `clear_fault = 1` initializes the count and sticky flags.
Disable alone and an enabled fault clear both retain the count. The
[block fault acceptance trace](../target-spec.md#block-fault-acceptance-trace)
starts with this initialization. It verifies flushing of a full, stalled
FIFO on the first trip, the latched fault and source bit on a retrip, and
counter retention through recovery. An accepted `test_req` and an enabled
fault clear each suppress transfer on the restart edge. The trace checks
each control with a ready consumer and a queued word, then checks for an
empty FIFO and a fresh first word after qualification.
`HealthMonitor.fault` checks single-trip timing in the smoke fixture.

Under the spec's healthy-source and conditional restart assumptions, the
retrip bound is `((N + 1)·L + ceil(L/W))·α_test`. With N = 6, L = 1024
and an 8 MHz sample clock, the model gives mean intervals of at least
1.82 days per first trip and about 6.1 × 10⁶ years per false latch. The
numbers are conditional examples. The full calculation must use the
configured qualification length and a conditional bound supported by data.

A liveness RCT observes its own synchronized ring bit even when the XOR
looks healthy. The APT degenerates if its required cutoff exceeds W, as
at H ≤ 0.04 at the design α. Balanced periodic streams can pass all of
these tests (see §8).

### 7. Rate, power and area

- **RATE ≥ 2.0 Mbit/s conditioned** (stretch ≥ 10), sustained at `tt`,
  1.2 V, 25 °C, `f_s = 8.0 MHz`. Every number of the draft row is kept.
  **Flagged `HIGH-RISK` and `GATE`**: §"First-cut sizing" shows the floor
  needs an SG13G2 jitter-energy constant nobody has measured, inside the
  gf180 range only for a near-minimum-size delay cell.
- **PWR ≤ 1.0 mW** active (stretch ≤ 0.4) at `tt`, 25 °C, 1.2 V. 25 °C is
  kept and its reason is now stated: it is the digital library's typical
  liberty corner, so both partitions are quoted at one temperature. The
  analog planning split for the first cut is 0.5 mW rings, ≤ 0.25 mW
  samplers and combiner, ≤ 0.25 mW digital.
- **AREA ≤ 0.04 mm²** (stretch ≤ 0.02): the block bounding box, guard ring
  in, pad ring out, read from `klt economy`. A two-word output FIFO and the
  port list of the spec are the whole register surface, adopted from
  gf180-trng's DR-0020 after its FIFO-dominated digital section missed the
  area row by 3.5× (DR-0019).
- **AREA-EFF**: `bbox_tightness` = 1.0, dead margins ≤ 5 µm per edge, no
  empty region above 10 % of the box, utilization ≥ 0.40 (stretch ≥ 0.60),
  and an `economy-review` pass. The three hard bounds are the convention's
  own; 5 µm and 10 % are chosen here (E) for a block of this size (at
  0.04 mm², 10 % is a 63 µm square). The utilization floor is the low end
  of the convention's mixed-signal range (0.40–0.65) and is provisional by
  that convention's own rule: analog-kind floors are set from a block's own
  evidence, so the first `klt economy` read may move it by record.

### 8. Injection resilience

The Proposed INJ target applies at the spec's sweep points from 10 kHz
to 200 MHz with ±30 mV sinusoidal ripple, including the dense sets
around ring and sample-clock harmonics and sub-harmonics. At a swept
point the H-RAW floor must hold or the first health-test trip must gate
conditioned output within 2048 samples. A second trip during
requalification is what latches `fault`. The stopped-ring control
verifies both events using the configured liveness cutoff.

The other zero-noise controls check a stuck raw stream and record whether
the tests see balanced periodic lock or deterministic non-integer ring
ratios. The sampled-XOR architecture draws on Sunar–Martin–Stinson (2007).
Continuous-band coverage and detection of all locked states require
further evidence (see spec open item 13).

### 9. PDK devices, metals and pin

- **Devices**: `sg13_lv_nmos` and `sg13_lv_pmos` only (PSP 103.6; card
  maximum drain-source 1.5 V; valid L 0.13–10 µm, W 0.15–10 µm — P,
  `sg13g2_moslv_parm.lib`). No `sg13_hv` device (a 3.3 V thick-oxide device
  at 1.2 V buys nothing and its larger switched energy costs rate inverse
  squarely), no HBT (the issue names CMOS jitter; an HBT noise source would
  be a different block). Where the starve bias or decoupling needs a
  passive, select `rppd` or `rsil` resistors and `cap_cmim` or `cap_rfcmim`
  MIM capacitors. Each instantiated family's corners join the matrix.
  Both MIM models draw a local area-capacitance factor. The extracted
  `cparasitic` subcircuit has only a global process multiplier. Using an
  intentional MOM capacitor would require a validated local-mismatch model
  and a revision to this decision. [Pinned capacitor models](https://github.com/IHP-GmbH/IHP-Open-PDK/blob/5cccb161f7492697cfa52eb14dc03beb00bdca9e/ihp-sg13g2/libs.tech/ngspice/models/capacitors_mod_mismatch.lib#L26-L120)
- **Mismatch**: `mos_*_mismatch` sections with `mm_ok = 1` (P —
  `sg13g2_moslv_mod_mismatch.lib`; LV nMOS `delvto` 3.9 mV·µm, `factuo`
  0.5 %·µm, `dw` 4 nm, `dl` 2 nm; LV pMOS 2.2 mV·µm, 0.33 %·µm, 4 nm, 2 nm —
  `sg13g2_moslv_mismatch.lib` lines 20–28). Neither IHP document publishes a
  matching coefficient or a noise level; the values are the models'.
- **Digital library**: IHP's `sg13g2_stdcell`, the only 1.2 V standard-cell
  library in the pinned PDK. 1 gate equivalent (`sg13g2_nand2_1`) is 7.26 µm².
- **Metals**: intra-cell routing and cell power rails on Metal1 (horizontal);
  block signal routing Metal2/Metal3; supply straps on TopMetal1 (vertical,
  2 µm thick, 18 mΩ/□ typical — P, `sg13g2_tech.lef`, process spec §2.13).
  Each ring has its own supply branch from the block rail.
- **Pin**: IHP-Open-PDK release v0.3.0, commit `5cccb161`, the release the
  fleet's PDK bootstrap pins and sanity-checks (S — `2AMLogic/pdks`). A
  later release exists (v.0.4.0, 2026-11-19); moving to it re-reads every
  (P) row first.

### 10. Corner matrix and statistical campaigns

- Analog SPICE: 5 MOS sections × 3 temperatures (−40, 25, 125 °C) × 3
  supplies (1.08, 1.20, 1.32 V) = 45 points, full factorial. These are
  the harness defaults. Its recording gate checks all 45 tuples against
  these axes even when a manifest selects a smaller or different sweep.
  For example, substituting 27 °C for 25 °C leaves 15 required tuples
  missing. The 25 °C nominal matches the typical Liberty corner (§7).
- Each instantiated resistor or capacitor family adds an independent axis
  with three settings, giving 45, 135 or 405 complete analog tuples. The
  nominal tuple uses typical passive sections. A moving MOS reading can
  pass the harness's aggregate self-test while a passive stays at typical.
  For each instantiated passive model, require the isolated three-section
  measurement and forced-typical failure in the
  [corner procedure](../target-spec.md#operating-box-and-verification-corners).
- Digital STA uses the three paired Liberty corners IHP ships at 1.2 V
  class. Use the [row test conditions](../target-spec.md#test-conditions)
  for acceptance. For example, PWR binds at nominal with corner envelopes
  reported separately, COND uses bit-exact vectors, and PDN requires the
  P&R, LVS and ERC reads on the same routed digital revision.
- For H-RAW, rank all complete analog tuples with mismatch off. Select the
  three lowest entropy margins and the fourth if within screening uncertainty
  of the third. Add the three fixed PVT points from the spec with typical
  passive sections. Deduplicate by the full tuple. Run ≥ 1000 draws per
  selected tuple at its screened supply, temperature and process settings.
  Use the spec's [mismatch section mapping](../target-spec.md#operating-box-and-verification-corners)
  for MOS and each instantiated passive family. The pinned PDK's
  `cornerRES.lib` and `cornerCAP.lib` use separate model files for local
  mismatch. Each `*_mismatch` section retains its `typ`, `bcs` or `wcs`
  global process parameters and loads device models that draw local
  variation in the supported devices with `mm_ok = 1`. Record the seed,
  tuple ID and loaded sections per draw. MOS alone could account for all
  the spread in the combined run. At each selected tuple, isolate each
  instantiated mismatch-capable model and compare its device value across
  identical seed lists with its local mismatch enabled and disabled.
  Require spread only in the enabled case.
- No capacitor control result is recorded here. The committed SPICE deck
  (`sim/ro-smoke/deck/ro_smoke.sp`) contains only MOS inverters, so a
  capacitor control run would not be replayable from this repository. DUT
  acceptance requires records from its own instantiated models and
  selected tuples, with the deck, invocation and PDK pin committed.
- A draw passes if the entropy bound on its own jitter statistics meets
  the H-RAW floor. At 1000 draws a tuple passes at ≤ 4 failures (yield ≥ 99 %
  at 95 % one-sided confidence, Clopper–Pearson). Report the failure count,
  draw count and confidence limit per tuple, the selected IDs and the
  omitted count `n_grid − n_covered`. Yield applies to each tested tuple
  separately. An omitted passive setting needs its own evidence or a
  validated bound.
- **Transient noise:** characterize each binding corner with at least
  eight fresh processes and the per-run records in the
  [trial protocol](../target-spec.md#transient-noise-trials). Cross-run
  independence remains unverified. klayout-tools PR #5876 added a
  reproducibility note and a seed for `trrandom`. The chosen `trnoise`
  source still has no replayable seed.
- Expected entropy-binding corner: `mos_ss` / +125 °C / 1.08 V, by sibling
  precedent (gf180-trng DR-0015) and by the law's dependence on `T`, `V³`
  and drive current. A measured binding corner supersedes the expectation.

### 11. Digital power-delivery plan

The [three reads in `flow/README.md`](../../flow/README.md) apply to
the same routed digital revision. For the pinned `sg13g2_stdcell`,
`power.pdn: true` accompanies `power.tapless: true` and a null tapcell
master. The PDK ships no separate tap or endcap master. The gate-level
LVS must match signals and power, and the ERC must demonstrate well and
substrate ties on the routed layout and isolated VDD/VSS islands. Inspect
the cell GDS and provide verified tie structures if existing ties do
not cover the layout.

### 12. What "ratified" means here

Ratified scope and Proposed targets, none met. A row that a later measurement shows cannot be
met is a **superseding decision record**, never an edit to this one or to
the table. No later result relaxes a row to make itself pass. The security
rows — H-RAW, H-COND, HT, the raw tap — are the ones this record would
defend first: if the gate measurement shows rate and power cannot both hold
at the H-RAW floor, the RATE row is the one this record expects to move, as
it did in both siblings; whether PWR or RATE gives first is an operator
ruling at that time, not a decision made now.

## Public literature, standards and datasheet comparison

| Source | What it is | Rate / power / area it reports | Health tests, conditioning | What this record takes from it |
|---|---|---|---|---|
| NIST SP 800-90B (January 2018), DOI 10.6028/NIST.SP.800-90B | Recommendation for entropy sources used for random bit generation | none | RCT and APT (§4.4); start-up over ≥ 1024 samples, on-demand test, tests before conditioning, α band 2⁻²⁰–2⁻⁴⁰ (§4.3); vetted conditioner list (§3.1.5.1.1); non-vetted credit `min(Output_Entropy, 0.999·n_out, h′·n_out)` (§3.1.5.2); XOR-combined sampled rings are one noise source (§3.1.6) | the formulas, the α band, the credit rule, the start-up requirement — read from the document |
| OpenTitan `ENTROPY_SRC`, `hw/ip/entropy_src/doc/theory_of_operation.md` @ `a2622806` (lowRISC) | Open-source hardware entropy-source block: health tests, then a conditioning unit | not stated in the theory of operation | RCT, APT, bucket and Markov tests on raw symbols; FIPS/CC mode conditions with SHA-3, compressing each window of tested symbols into 384 bits; start-up = two passing windows; alert threshold two | the start-up-window structure, the two-failure alert threshold, the observe path for validation (our raw tap); and the contrast — it conditions with a *vetted* function, which is this block's stretch |
| ESP-IDF, "Random Number Generation" (ESP32-C6) | Public documentation of a microcontroller hardware RNG | not stated | thermal noise and asynchronous clock mismatch; an asynchronous clock "increases the RNG entropy by introducing circuit metastability"; without an enabled entropy source the output "should be considered as pseudo-random only" | a public instance of the hybrid (noise + async sampling + metastability) and of saying plainly when the source is off — our sticky `fault` |
| Sunar, Martin, Stinson, IEEE Trans. Computers 56(1):109–119, 2007, DOI 10.1109/TC.2007.250627 | "A Provably Secure True Random Number Generator with Built-In Tolerance to Active Attacks" | — | an array of independent rings, XOR-combined ahead of sampling, with a proof of tolerance to active (injection) attacks (as both siblings' records describe it) | the injection-tolerance argument behind §1 and the INJ row |
| Markettos, Moore, CHES 2009, LNCS, DOI 10.1007/978-3-642-04138-9_23 | "The Frequency Injection Attack on Ring-Oscillator-Based True Random Number Generators" | — | — | the threat the INJ row and the N ≥ 2 requirement answer |
| Baudet, Lubicz, Micolod, Tassiaux, J. Cryptology 24(2):398–425, DOI 10.1007/s00145-010-9089-3 | "On the Security of Oscillator-Based Random Number Generators" | — | — | the per-bit entropy bound in §2, as quoted by gf180-trng DR-0007 (the paper itself was not read for this record) |
| Lubicz, Fischer, J. Cryptology 37(2), 2024, DOI 10.1007/s00145-024-09494-6 | "Entropy Computation for Oscillator-based Physical Random Number Generators" | — | algorithms giving an entropy-rate lower bound from jitter statistics, through a conditioner to the generator output | confirmation that the model's shape (jitter statistics → bound → conditioner) is the state of the art; the reference for later refinement |
| Vasyltsov, Hambardzumyan, Kim, Karpinskyy, CHES 2008, LNCS, DOI 10.1007/978-3-540-85053-3_11 | "Fast Digital TRNG Based on Metastable Ring Oscillator" | — | — | the metastability alternative of §"Alternatives" (title-level; note gf180-trng's survey lists different authors) |
| Holleman, Bridges, Otis, Diorio, IEEE JSSC 43(5):1324–1336, 2008, DOI 10.1109/JSSC.2008.920327 | "A 3 µW CMOS True Random Number Generator With Adaptive Floating-Gate Offset Cancellation" | 3 µW | — | a metastability source needs offset cancellation — the mismatch sensitivity that keeps it a stretch item |
| Tokunaga, Blaauw, Mudge, IEEE JSSC 43(1):78–85, 2008, DOI 10.1109/JSSC.2007.910965 | "True Random Number Generator With a Metastability-Based Quality Control" | — | quality control built on the metastable element | — |
| Petrie, Connelly, IEEE TCAS-I 47(5):615–621, 2000, DOI 10.1109/81.847868 | "A noise-based IC random number generator for applications in cryptography" | — | — | the direct-noise-amplification alternative, rejected in §"Alternatives" |
| Bucci et al., IEEE Trans. Computers 52(4):403–409, 2003, DOI 10.1109/TC.2003.1190581 | "A high-speed oscillator-based truly random number source for cryptographic applications on a smartcard IC" | — | — | existence of high-speed oscillator-based sources on smart-card silicon (title-level; no figure taken) |
| Monteiro, Oliveira, Casaleiro, YEF-ECE 2022, DOI 10.1109/YEF-ECE55092.2022.9849994 | "True Random Number Generator Implemented in 130 nm CMOS Nanotechnology" — a *simulated* hybrid of oscillators and a chaotic circuit | 25 Mbit/s at 1.19 mW, 47.6 pJ/bit (simulation) | the authors report they could not run all statistical tests | the only 130 nm rate/power datapoint obtained; against it this block's target is ≤ 500 pJ/bit at 2.0 Mbit/s and ≤ 100 pJ/bit at the stretch — 10× less efficient than a simulation whose statistical testing was incomplete |
| gf180-trng (3.3 V, public, `main` @ `d642fe44`) | the fleet's first TRNG | ratified > 1 Mbit/s, moved to > 2 kbit/s; power 748 µW against < 500; area 0.173 mm² against < 0.05 | RCT/APT at 2⁻⁴⁰ (81 / 824), latch and gate, start-up test; CRC-32 K = 8 | the sizing law, the jitter-energy law, the health-test record, the FIFO lesson |
| sky130-trng (1.8 V, public, `main` @ `ef273b8d`) | the fleet's port of that design | 50 kbit/s behind a ~78 kbit/s combiner ceiling; 0.126 mm² against < 0.05 | same architecture | the combining-bandwidth ceiling that decides §1; the RCT/APT blind spot |

No commercial TRNG datasheet with a validated 130 nm lightweight-conditioner
datapoint was obtained for this record; the table above is what was read.

## Sibling adopt-or-keep decisions

| Decision | Sibling | Here | Why |
|---|---|---|---|
| XOR the ring outputs ahead of one sampler | gf180-trng DR-0007 §1, sky130-trng DR-0003 | **not adopted** — sample each ring, then XOR | measured combiner ceiling (sky130) and combiner power (gf180), both worse on faster rings |
| Sizing law `Q_array ≥ 1.5 × 3.96 × 10⁻³`; no piling-up bonus; no flicker credit | gf180-trng DR-0007 §2 | adopted as written | the durable part of both siblings' records |
| Jitter-energy form `Q ∝ a·k_B·T·T_s·P/E_cycle²` | gf180-trng DR-0010 `(★)` | adopted as the planning law | the only measured link between rate, power and entropy in the fleet; its constants are gf180's |
| RCT/APT formulas, W = 1024, α = 2⁻⁴⁰, parameterized in H | gf180-trng DR-0002 | adopted; bound restated as α ≤ 2⁻³⁰; 2⁻⁴⁰ becomes the *block* budget, per-test 2⁻⁴³ | the spreadsheet recipe reproduces Table 2; implementation checks the reference-inclusive tail |
| Latch `fault` on the first trip | both siblings | **not adopted** — gate and flush on first trip, latch on second during requalification | the Proposed healthy-source model gives a mean first-trip interval of 1.82 days at 8 MHz for N = 6 |
| Per-ring liveness RCT, cutoff `C_LIVE` from `H_ring` | gf180-trng DR-0016 | adopted; every ring already has a sampler, whose bit crosses the partition | a stopped ring is a silent entropy collapse the combined tap hides |
| CRC-32 LFSR conditioner, non-vetted | gf180-trng DR-0008, sky130-trng DR-0004 | adopted, **K = 4 instead of 8** | the `Output_Entropy` term meets the 0.99 target down to H = 0.2657; rate is the scarce resource here |
| Non-vetted credit cap 0.85 | gf180-trng DR-0008 | **not adopted** — 0.999 | that record states its constant was recalled from memory; the 2018 text reads 0.999 (§3.1.5.2) |
| Raw tap at the sampler output, never gated; fixed external sample clock | gf180-trng DR-0001, DR-0012-sampler; sky130-trng DR-0004 | adopted | unchanged |
| Behavioural model normative, RTL implements it | gf180-trng DR-0009, sky130-trng DR-0004 | adopted | the split `verification/` is built on |
| Transient-noise method: `.noise`-derived, shunt-current `trnoise`, calibrated per deck | sg13g2-dll record 0014 | adopted with its caveats | the only validated noise method on this PDK and toolchain |
| Corner conventions: 5 MOS sections, 3 temperatures, ±10 % supply, passives where instantiated | sg13g2-pll `spec/target-spec.md` operating box; `sim/harness/corners.py` | adopted; nominal temperature 25 °C | the digital library's typical corner is 25 °C; one temperature for both partitions |
| Lag-k correlation monitor | sky130-trng DR-0015 | not adopted (declined there too) | area and the dependence-aware cutoff were not justified |

## First-cut sizing (derived arithmetic, not a measurement)

Every figure here rests on the sizing threshold `Q_H₀`, itself a planning
estimate (§2, spec open item 8): this table is a planning window, not a rate
bound.

What the RATE row asks of constraint 1, with the constants the fleet has
measured and planning values for the rest. Planning values (E): switched
capacitance per stage 1.5 or 2.5 fF (minimum-size `sg13_lv` inverter, no
added load), ring power 0.5 mW total, `E_cycle = n · C · VDD²`. Measured
(S): `a` = 1.79 (gf180 plain inverter ring, 27-point grid) and 7.32 (gf180
series-starved cell at its binding corner). Requirement: 8.0 Mbit/s raw at
M = 1.5.

| Cell | `E_cycle` | `a` | `f_s,max`, −40 °C | `f_s,max`, +125 °C | Conditioned at K = 4, −40 °C | `a` needed for 8.0 Mbit/s, −40 °C / +125 °C |
|---|---|---|---|---|---|---|
| 5 stages, 1.5 fF | 1.08 × 10⁻¹⁴ J | 1.79 | 4.2 Mbit/s | 7.1 Mbit/s | 1.0 Mbit/s | **3.5 / 2.0** |
| 5 stages, 1.5 fF | 1.08 × 10⁻¹⁴ J | 7.32 | 17.0 Mbit/s | 29.0 Mbit/s | 4.2 Mbit/s | 3.5 / 2.0 |
| 5 stages, 2.5 fF | 1.80 × 10⁻¹⁴ J | 1.79 | 1.5 Mbit/s | 2.6 Mbit/s | 0.4 Mbit/s | 9.6 / 5.6 |
| 5 stages, 2.5 fF | 1.80 × 10⁻¹⁴ J | 7.32 | 6.1 Mbit/s | 10.4 Mbit/s | 1.5 Mbit/s | 9.6 / 5.6 |
| 3 stages, 1.5 fF | 0.65 × 10⁻¹⁴ J | 1.79 | 11.5 Mbit/s | 19.7 Mbit/s | 2.9 Mbit/s | 1.2 / 0.7 |
| 11 stages, 2.5 fF | 3.96 × 10⁻¹⁴ J | 7.32 | 1.3 Mbit/s | 2.2 Mbit/s | 0.3 Mbit/s | 46 / 27 |

Read it as a window, not an answer:

- **The RATE floor needs `a` ≈ 2–3.5** if the delay cell switches about
  1.5 fF per stage in five stages, and ≈ 5.6–9.6 at 2.5 fF. The first is
  inside the gf180 range, the second mostly outside it. The delay cell's
  switched energy decides as much as the jitter constant does — it enters
  squared.
- **Fewer, smaller stages are better for entropy** at fixed ring power (a
  three-stage starved ring only if the cell's small-signal gain sustains a
  rail-to-rail oscillation — gf180-trng's did not, which is why it shipped
  eleven), and a slower ring period is bought with ring count, not with
  stage count or load: each ring must still be slow enough for its sampler
  (§3, constraint 2), so a real design trades N against `T₀` at fixed
  `E_cycle`. The last row puts gf180-trng's eleven-stage ring geometry at
  this supply, to show what a stage count costs here.
- **The stretch (10 Mbit/s conditioned, 40 Mbit/s raw) needs five times
  these `a` values** (8 → 40 MHz at fixed ring power and `E_cycle`): above every binding-corner constant the fleet has
  measured. It stays a stretch.
- The window says nothing about `a` on SG13G2. The sg13g2-dll known case (one
  minimum-size inverter, 133 fs switched-stage timing spread at the typical
  point) is a single corner of a method still `proposed`, not a ring, and is
  not used to infer `a`.

The jitter-energy bench — `a` and `E_cycle` on the chosen cell across the
full analog grid — is therefore the first consumer of the sim harness (issue
#3), and its result decides whether the RATE row stands.

## Alternatives considered

### XOR the ring outputs ahead of one sampler (the siblings' topology)

- **What**: one analog XOR tree feeding a single sampler; the raw tap is one
  analog node.
- **Why plausible**: adopted twice (ratified on gf180-trng, proposed on
  sky130-trng); one sampler to characterize; the raw tap is literally one
  node.
- **Why rejected**: the combiner's bandwidth limits the ring count to
  `N ≤ floor(T₀/(2·w_90))`, while the entropy law needs a minimum `N` that
  rises as the sample period shortens; the crossing capped the raw rate at
  ~78 kbit/s on sky130 (DR-0003), and on this PDK the rings are expected to
  be faster still (unmeasured); the tree was 44–56 % of the entropy-source power on
  gf180 at N = 4. The single-node raw tap is preserved in the sampled form.

### Metastability as the primary source

- **What**: a latch or flip-flop driven to its balance point; entropy per
  resolution event.
- **Why plausible**: precedented (Vasyltsov et al. 2008; Tokunaga et al.
  2008) and in principle fast.
- **Why rejected**: its balance point is offset-sensitive — Holleman et al.
  2008 exists because of it — so it needs calibration circuitry and its own
  mismatch Monte Carlo; and its resolution statistics are far harder to
  substantiate in transient noise than phase jitter is. Kept as the stretch
  tap, with the same scoping the siblings gave it.

### Direct thermal-noise amplification

- **What**: resistor or diode noise, amplified, sliced by a comparator.
- **Why plausible**: the mechanism is simulatable with `.noise`.
- **Why rejected**: no comparator or amplifier IP in the open PDK (P —
  `libs.ref` holds `sg13g2_io`, `sg13g2_pr`, `sg13g2_sram` and
  `sg13g2_stdcell`); a chopper-stabilized chain for the flicker and offset
  budget pushes against every area and power row. Rejected by gf180-trng's survey on the same
  grounds; nothing measured here since changes that.

### von Neumann conditioning

- **What**: consume pairs, emit on `01`/`10`.
- **Why plausible**: under 100 gate equivalents; exactly unbiased for any
  stationary bias on independent samples; yield `p(1−p)`, 0.207 to 0.25 per
  raw bit against K = 4's 0.25.
- **Why rejected**: its rate is data-dependent, so the sustained floor is a
  random variable, and gf180-trng rejected it for the same reason. Decisive
  here: under the standard's own credit formula a 2-in/1-out non-vetted
  stage is credited 0.263 bit/bit at H = 0.5 (derived), so the H-COND row
  could not be credited at 0.99 however unbiased its output.

### A lightweight cryptographic extractor

- **What**: a compact sponge or stream cipher as conditioner.
- **Why plausible**: "cryptographic" suggests credit.
- **Why rejected**: SP 800-90B credits only its vetted list (HMAC, CMAC,
  CBC-MAC with AES; FIPS 180/202 hashes; Hash_df; Block_Cipher_df) beyond the
  non-vetted rule, and every lightweight primitive is outside that list. It
  would cost area and power for no creditable gain over an LFSR.

### A vetted conditioner now (full-entropy credit)

- **What**: serialized AES-CBC-MAC or SHA-3.
- **Why plausible**: the H-COND stretch; OpenTitan ships a SHA-3 conditioner.
- **Why rejected for v1**: the only costed fleet figure is gf180-trng's
  88–124 % of its block budget at 3.3 V (a literature gate count, never
  synthesized). This library's gate is smaller, so the answer may differ —
  a costed estimate is the gate on the stretch, not a decision to make
  without it.

### α = 2⁻³⁰ as the design point; latch on the first trip

- **What**: the issue's number used directly, siblings' latch policy.
- **Why plausible**: most sensitive cutoffs (61 / 810).
- **Why rejected**: the RCT's worst-case false-alarm rate is α per sample —
  a latching `fault` every 134 s at 8 MHz. The two-trip policy restores a
  usable block at either α; the block budget 2⁻⁴⁰, split to 2⁻⁴³ per test,
  then keeps even the non-latching trip rarer than one a day across every
  trip source for N ≤ 6.

### Lower the RATE row now

- **What**: ratify a rate the first-cut window supports at the plain-cell
  constant (1.0–1.8 Mbit/s conditioned on the first row of the table).
- **Why plausible**: both siblings' rate rows ended below their drafts
  (sky130-trng by 20×, gf180-trng by 500×); starting lower avoids a certain
  superseding record.
- **Why rejected**: no SG13G2 measurement contradicts the operator's floor,
  and this block's job is to find out what the PDK can do — moving the goal
  before the first measurement is exactly the "relax the spec to make a
  result pass" the repository forbids, run backwards. The row is flagged,
  its gate is named, and the superseding record is the sanctioned path.

### Nominal temperature 27 °C (PDK card and sibling convention)

- **What**: quote SPICE rows at the models' extraction temperature, as the
  SG13G2 siblings do.
- **Why rejected**: the digital library's typical liberty corner is 25 °C
  and the README draft said 25 °C. One temperature for both partitions, 2 °C
  inside the characterized range, and no change to a draft number.

## Consequences

- **Design work can start** against every row: the topology, the model, the
  conditioner, the health tests and the corner matrix are settled.
- **The first bench is decided**: the jitter-energy characterization on
  SG13G2 (`a`, `E_cycle`, sampler aperture) gates ENT-SRC, RAW-TAP, RATE and
  the H-RAW verdict. Until it exists, N, the ring stage count and the ring
  period are open by design.
- **The RATE row may not survive measurement.** If it does not, the
  superseding record moves RATE — and with it the RAW-TAP floor, TTFV and the
  false-alarm intervals, which are arithmetic on it — by evidence, in the
  open.
- **The entropy figures are planning estimates until a low-`Q` bound exists.**
  Flicker is excluded from the transient estimate. Static calibration may
  overpredict switched-stage jitter, and the expression is still missing a
  conditional min-entropy derivation for the sampled XOR at low `Q`.
- **Statistical closure for the transient-noise trials remains open.**
  Report the `trnoise` replay limitation and unverified independence beside
  the trial results. Closing spec open item 5 requires both waveform
  replay and a documented basis for independent trial streams. Mismatch
  draws have their own recordable seeds and replay procedure.
- **Two-word FIFO and the port list are frozen** as the register surface;
  adding registers or FIFO depth is a spec change with an AREA consequence.
- **The metastability tap carries its own mismatch risk** and is not covered
  by the ring array's injection-tolerance argument.
- **Routed body ties remain to be verified.** The tapless PDN procedure
  requires ERC on the block's routed GDS.
- **Sibling correction owed, out of scope here**: gf180-trng DR-0008's
  non-vetted cap and its survey's author list for Vasyltsov et al. should
  be corrected in that repository.
- **What this record does not do**: claim any row is met, estimate
  min-entropy on this PDK, fix N, or choose the ring's stage count and
  period.

## Reproduction

Every derived number above — `Q_H₀`, the cutoff table, the credit figures,
the false-alarm intervals and the first-cut window — comes out of the
following, Python 3 standard library only. It reproduces SP 800-90B Table 2
(941, 840, 748, 664, 589 at α = 2⁻²⁰) and gf180-trng DR-0002's 81 / 824
as spreadsheet-recipe checks. It also checks the reference-inclusive
cutoffs, CRC vector, re-run length and false-alarm examples.

```python
import math
kB = 1.380649e-23
C = 4.0 / (math.pi ** 2 * math.log(2))          # 4 / (pi^2 ln 2)

def H_of_Q(Q): return 1.0 - C * math.exp(-4 * math.pi ** 2 * Q)
def Q_of_H(H): return -math.log((1.0 - H) / C) / (4 * math.pi ** 2)
Q_H0 = Q_of_H(0.5)                              # 3.964e-3; Q(0.75) = 2.152e-2

def c_rct(H, bits): return 1 + math.ceil(bits / H - 1e-12)
def apt_tail(cutoff, H, W=1024, *, count_reference=True):
    p = 2.0 ** -H
    n = W - int(count_reference)
    matches = cutoff - int(count_reference)
    return sum(math.comb(n, k) * p ** k * (1 - p) ** (n - k)
               for k in range(matches, n + 1))

def c_apt(H, bits, W=1024, *, count_reference=True):
    p, alpha = 2.0 ** -H, 2.0 ** -bits
    n = W - int(count_reference)
    tail = 0.0
    best = None
    for k in range(n, -1, -1):
        tail += math.comb(n, k) * p ** k * (1 - p) ** (n - k)
        if tail > alpha:
            break
        best = k + int(count_reference)
    if best is None:
        raise ValueError("no reachable APT cutoff")
    return best

def crc32_word(bits):
    state = 0
    for bit in bits:
        feedback = (state & 1) ^ bit
        state = (state >> 1) ^ (0xEDB88320 if feedback else 0)
    return state

def output_entropy(n_in, n_out, n_w, h_in):    # SP 800-90B 3.1.5.1.2
    P_hi = 2.0 ** -h_in
    P_lo = math.exp(math.log1p(-P_hi) - math.log(2.0 ** n_in - 1.0))
    n = min(n_out, n_w)
    a = 2.0 ** (n_in - n)                       # exponent uses min(n_out, n_w)
    psi = a * P_lo + P_hi
    omega = (a + math.sqrt(2.0 * n * a * math.log(2.0))) * P_lo
    return -math.log2(max(psi, omega)), -math.log2(psi), -math.log2(omega)

def alpha_block(alpha_test, N, W=1024):        # union bound over every trip source
    return (N + 1) * alpha_test + alpha_test / W
def p_second_trip(alpha_test, N, length, W=1024):
    return ((N + 1) * length + math.ceil(length / W)) * alpha_test

if __name__ == "__main__":
    print(f"Q_H0 = {Q_H0:.3e}   Q(0.75) = {Q_of_H(0.75):.3e}   H(M*Q_H0) = {H_of_Q(1.5 * Q_H0):.4f}")
    for bits in (30, 40, 43):
        print(f"alpha=2^-{bits}: " + "  ".join(f"H={H}: {c_rct(H, bits)}/{c_apt(H, bits)}" for H in (0.5, 0.75, 1.0)))
    table_2 = [c_apt(H, 20, count_reference=False)
               for H in (0.2, 0.4, 0.6, 0.8, 1.0)]
    assert table_2 == [941, 840, 748, 664, 589]
    assert (c_rct(0.5, 40), c_apt(0.5, 40, count_reference=False)) == (81, 824)
    print("Table 2 check:", table_2)
    assert c_apt(1.0, 40, count_reference=False) == 625
    assert c_apt(1.0, 40) == 626
    print("Fair APT tails in units of 2^-40:", *(apt_tail(c, 1.0) * 2**40 for c in (625, 626)))
    assert c_apt(0.5, 43) == 828
    assert c_apt(1.0, 14) == 575
    print("Fair APT expected trips over 1e6 windows:", 1e6 * apt_tail(575, 1.0))
    word = crc32_word((octet >> i) & 1 for octet in range(16) for i in range(8))
    assert word == 0x2275A9DD
    print(f"CRC-32 known-answer word: 0x{word:08X}")
    for n_in, n_out, H in ((2, 1, 0.5), (128, 32, 0.5), (96, 32, 0.5), (256, 32, 0.5)):
        oe = output_entropy(n_in, n_out, n_out, H * n_in)[0]
        print(f"n_in={n_in} n_out={n_out} H={H}: Output_Entropy={oe:.4f} bit, h_out={min(oe, 0.999 * n_out):.4f} bit")
    # Conditioner crossovers (128 -> 32): psi sets the result; omega binds only where a is small.
    for H in (0.30, 0.2928, 0.2657, 0.25):
        oe, psi_b, om_b = output_entropy(128, 32, 32, H * 128)
        print(f"128->32 H={H}: Output_Entropy={oe:.4f} bit = {oe / 32:.5f} bit/bit (psi {psi_b:.4f}, omega {om_b:.4f})")
    oe, psi_b, om_b = output_entropy(40, 32, 32, 40.0)
    assert om_b < psi_b, "omega must bind at n_in=40, n=32, H=1.0"
    print(f"40->32 H=1.0: omega binds: Output_Entropy={oe:.4f} bit (psi {psi_b:.4f}, omega {om_b:.4f})")
    # Health-test false alarms for the whole block, N = 6, per-test alpha 2^-43, f_s = 8 MHz.
    at, N, fs = 2.0 ** -43, 6, 8.0e6
    live = c_rct(0.04, 43)
    length = max(1024, c_rct(0.5, 43), live)
    assert length == live == 1076
    print(f"Stopped-ring retrip at sample {live} of {length}; P(second|first) ≤ {p_second_trip(at, N, length):.3g}")
    ab, p2 = alpha_block(at, N), p_second_trip(at, N, length=1024)
    print(f"N={N}: alpha_block={ab:.3e} (2^-40={2.0 ** -40:.3e}); first trip every {1 / (ab * fs) / 86400:.2f} d; "
          f"P(second|first)={p2:.2e}; latch every {1 / (ab * fs) / p2 / 3.156e7:.2e} yr")
    M, V = 1.5, 1.2
    for Cs in (1.5e-15, 2.5e-15):
        for n in (3, 5, 11):
            E = n * Cs * V * V
            for a in (1.79, 7.32):
                r = [a * kB * T * 0.5e-3 / (M * Q_H0 * E * E) for T in (233.15, 398.15)]
                amin = [8.0e6 * M * Q_H0 * E * E / (kB * T * 0.5e-3) for T in (233.15, 398.15)]
                print(f"C={Cs * 1e15:.1f} fF n={n:2d} a={a:5.2f}: R_raw,max = {r[0]:.2e}/{r[1]:.2e} bps (cold/hot); a_min(8 Mbit/s) = {amin[0]:.2f}/{amin[1]:.2f}")
```

The single-test false-alarm intervals are `1/(α·f_s)` for the RCT and
`W/(α·f_s)` for the APT; at α = 2⁻⁴⁰ and `f_s` = 8 MHz, 1.59 days and 4.5
years. The block's interval is `1/(α_block·f_s)` (§6): 1.8 days at α_test =
2⁻⁴³, N = 6 under the healthy-source assumptions of §6.

## References

Public sources only; every item was read or its metadata verified for this
record.

- NIST, *Recommendation for the Entropy Sources Used for Random Bit
  Generation*, SP 800-90B, January 2018. DOI 10.6028/NIST.SP.800-90B.
- lowRISC, OpenTitan `ENTROPY_SRC` theory of operation,
  `hw/ip/entropy_src/doc/theory_of_operation.md`, commit
  `a262280637afede11eea522a20acee4b4ef977c2` (2026-12-03).
- Espressif, ESP-IDF, "Random Number Generation" (ESP32-C6),
  <https://docs.espressif.com/projects/esp-idf/en/latest/esp32c6/api-reference/system/random.html>.
- IHP, *SG13G2 open source Process Specification*, Rev. 1.2 (2023-12-20);
  *SG13G2 Layout Rules*; model, mismatch and liberty files under
  `ihp-sg13g2/` — IHP-Open-PDK release v0.3.0, commit `5cccb161`.
- 2AMLogic, `pdks` — SHA-pinned ngspice/OSDI setup and mismatch/noise
  checks for seven open PDKs, `pdks/ihp-sg13g2/README.md`.
- Baudet, Lubicz, Micolod, Tassiaux, "On the Security of Oscillator-Based
  Random Number Generators," *Journal of Cryptology* 24(2):398–425, 2011.
  DOI 10.1007/s00145-010-9089-3.
- Lubicz, Fischer, "Entropy Computation for Oscillator-based Physical Random
  Number Generators," *Journal of Cryptology* 37(2), 2024.
  DOI 10.1007/s00145-024-09494-6.
- Sunar, Martin, Stinson, "A Provably Secure True Random Number Generator
  with Built-In Tolerance to Active Attacks," *IEEE Transactions on
  Computers* 56(1):109–119, 2007. DOI 10.1109/TC.2007.250627.
- Markettos, Moore, "The Frequency Injection Attack on
  Ring-Oscillator-Based True Random Number Generators," CHES 2009, LNCS,
  pp. 317–331. DOI 10.1007/978-3-642-04138-9_23.
- Vasyltsov, Hambardzumyan, Kim, Karpinskyy, "Fast Digital TRNG Based on
  Metastable Ring Oscillator," CHES 2008, LNCS, pp. 164–180.
  DOI 10.1007/978-3-540-85053-3_11.
- Holleman, Bridges, Otis, Diorio, "A 3 µW CMOS True Random Number Generator
  With Adaptive Floating-Gate Offset Cancellation," *IEEE Journal of
  Solid-State Circuits* 43(5):1324–1336, 2008. DOI 10.1109/JSSC.2008.920327.
- Tokunaga, Blaauw, Mudge, "True Random Number Generator With a
  Metastability-Based Quality Control," *IEEE Journal of Solid-State
  Circuits* 43(1):78–85, 2008. DOI 10.1109/JSSC.2007.910965.
- Petrie, Connelly, "A noise-based IC random number generator for
  applications in cryptography," *IEEE Transactions on Circuits and Systems
  I* 47(5):615–621, 2000. DOI 10.1109/81.847868.
- Bucci, Germani, Luzzi, Trifiletti, Varanonuovo, "A high-speed
  oscillator-based truly random number source for cryptographic
  applications on a smartcard IC," *IEEE Transactions on Computers* 52(4):403–409,
  2003. DOI 10.1109/TC.2003.1190581.
- Monteiro, Oliveira, Casaleiro, "True Random Number Generator Implemented
  in 130 nm CMOS Nanotechnology," 2022 International Young Engineers Forum
  (YEF-ECE), pp. 52–56. DOI 10.1109/YEF-ECE55092.2022.9849994.
- 2AMLogic, `gf180-trng` (`main` @ `d642fe44`): decision records DR-0001,
  DR-0002, DR-0007, DR-0008, DR-0009, DR-0010, DR-0011-rate, DR-0015,
  DR-0016, DR-0019, DR-0020; `spec/entropy-architecture-survey.md`.
- 2AMLogic, `sky130-trng` (`main` @ `ef273b8d`): decision records DR-0002,
  DR-0003, DR-0004, DR-0015; issue #300 as cited by DR-0015.
- 2AMLogic, `sg13g2-dll` (`main` @ `169f4124`): `spec/decisions/0014-row-6-noise-method.md`
  (status proposed); `sim/noise-method/`.
- 2AMLogic, `sg13g2-pll` (`main` @ `7f61b081`): `spec/target-spec.md`
  operating box (corner conventions).
- 2AMLogic, `klayout-tools`: `docs/design-evidence-tiers.md` (T1 checklist,
  block kinds, area-efficiency convention),
  [PR #5876](https://github.com/2AMLogic/klayout-tools/pull/5876) (source-specific
  transient-noise reproducibility), issue #1086 (area-efficiency convention).

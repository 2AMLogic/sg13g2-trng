# sg13g2-trng

A True random number generator on the [IHP SG13G2](https://github.com/IHP-GmbH/IHP-Open-PDK) open PDK,
designed by AI agents driving
[klayout-tools](https://github.com/2AMLogic/klayout-tools) and the open-source
flow — cocotb + Icarus and Yosys/OpenROAD on the digital side, xschem + ngspice
on the analog side.

It harvests thermal jitter/metastability noise on IHP SG13G2 into conditioned random bitstreams with built-in NIST SP 800-90B continuous health monitoring (`RCT` and `APT`) and a ready/valid digital interface.

## Status

```
Area (measured, post-layout): not yet measured
Design stage: schematic-sim
```

<!-- The two fields above are correct as they stand for a repo where nothing is
     built yet, so there is nothing to fill in here — only to keep current. They
     are a fixed-location summary a chip-level integrator reads without parsing
     the prose below, so the keys, their spelling, and their order do not change.

     Area (measured, post-layout): the as-built area of a DRC-clean,
     LVS-matched layout, as a number with units (e.g. 1.059 mm²), taken from
     this repo's own committed measurement. Never a target, a plan, or an
     estimate — the ratified bound is the AREA row of the target-specification
     table below. Until a layout exists, the literal "not yet measured".

     Design stage: exactly one token, from this ladder, in order —
     spec | schematic-sim | layout-DRC-LVS-clean | extracted-verified | silicon
     — describing what this repo has produced and recorded evidence for, never
     what it is aiming at. One token; not a range, not a hedge, not prose. -->

**Design stage: a candidate cell in simulation.** The target specification
is ratified by [`DR-0001`](spec/decision-records/DR-0001-target-spec.md)
(issue #1); no performance row is met, and nothing has been taped out or
measured in silicon. A candidate series-starved delay cell and a five-stage
ring built from it are committed as a SPICE netlist
([`design/starved-ring/`](design/starved-ring/README.md)), and the
jitter-energy bench ([`sim/jitter-energy/`](sim/jitter-energy/)) has
characterized the cell's jitter-energy constant `a` and per-cycle energy
`E_cycle` in simulation at the spec's three fixed tuples, with calibrated
transient noise and a noise-off control — the first slice of the gate
measurement behind `ENT-SRC`, `RAW-TAP` and `RATE` (issue #24). Its
append-only record places the measured `a` against the `DR-0001` planning
window and states, per tuple, whether the 8.0 MHz floor is inside it: `a`
measures 11.1–11.5 across the three tuples (95 % intervals 9.4–13.7) with
`E_cycle` 8.8–14.6 fJ, so the floor lies inside the window at each tuple by
this characterization. It
accepts nothing: the conditioned-throughput row stays flagged until the
full analog grid, mismatch and sampler evidence exist.

**Not being built yet:**
- **Full cryptographic DRBG / AES-CTR post-expander.** The integrator supplies the DRBG. This block provides the seed source, a raw-entropy tap for SP 800-90B assessment, continuous health tests, and lightweight conditioning.
- **Side-channel power/EM shielding ring** beyond clean differential/substrate isolation rules.

## Built agent-native

Every specification, decision record, testbench, and line of documentation in
this repo is produced by AI agents working from a ratified spec and an
append-only evidence trail — not human-authored work that agents merely
assisted with. Verification is the product: every claim traces to a recorded
result. Where the agents hit friction with the open-source tooling — most often
[klayout-tools](https://github.com/2AMLogic/klayout-tools) — that friction gets
filed as a public issue against the tool itself, so the fix benefits everyone
using IHP SG13G2, not just this repo.

## Target specification (architecture and verification scope ratified; performance rows proposed — `spec/decision-records/DR-0001-target-spec.md`, issue #1)

The rows are Proposed targets except the seven marked `RATIFIED (scope)` in `spec/target-spec.md` "Row status"; none is met: the candidate cell's simulation
characterization is a gate measurement, not evidence against any row's test condition. The full specification — the test condition, load model,
corner matrix, entropy model and health-test formulas behind each row — is
[`spec/target-spec.md`](spec/target-spec.md), and this table is kept
identical to it row for row.

| ID | Parameter | Target | Stretch |
|---|---|---|---|
| `VDD` | Supply (`VDD`, `sg13_lv` CMOS) | 1.2 V ± 10 % (1.08–1.32 V) across −40 °C to +125 °C | — |
| `ENT-SRC` | Entropy source | N free-running starved ring oscillators in `sg13_lv`, each sampled by its own sampler, the sampled bits XOR-combined; N set by the sizing law at the entropy-binding corner | metastability hybrid as a secondary tap on the ring core |
| `H-RAW` | Raw min-entropy (`H_min` per raw bit, stochastic noise model) | ≥ 0.50 bit/sample at the rated sample clock, worst-case PVT and mismatch | ≥ 0.75 bit/sample |
| `RAW-TAP` | Raw tap and sample-clock window | Unconditioned, un-gated raw-bit tap at the sampler output. Fixed sample clock `f_s`: 8.0 MHz ≤ `f_s` ≤ `f_s,max`, where `f_s,max` is the ceiling the sizing law sets at the entropy-binding corner | — |
| `H-COND` | Conditioned output min-entropy | ≥ 0.99 bit/bit, credited per SP 800-90B §3.1.5.2 for a non-vetted conditioner; raw bypass tap preserved for SP 800-90B testing | full-entropy credit through a vetted conditioner |
| `COND` | Conditioner | 32-bit CRC-32 LFSR compressor, state cleared per block, K = 4 (128 raw bits in, one 32-bit word out) | K = 8; a vetted conditioner |
| `HT` | Online health tests (NIST SP 800-90B §4.4) | Hardware RCT and APT on the raw stream, window W = 1024, false-positive rate α ≤ 2⁻³⁰ per evaluation per test (per-test design point 2⁻⁴³, so that all N + 1 per-sample tests and the APT stay inside a 2⁻⁴⁰ block budget for N ≤ 6: C_RCT = 87, C_APT = 828 at H₀ = 0.5), plus a per-ring liveness RCT on each ring's own sampled bit, start-up holdoff and sticky fault flag | — |
| `HT-FA` | Health-test false-alarm policy | A single trip gates output and re-runs the start-up test without latching; `fault` latches on a second trip during that re-run. Proposed mean intervals at `f_s` = 8.0 MHz under the healthy-source and conditional restart assumptions in the spec: first trip ≥ 1 day, spurious latch ≥ 10 years | — |
| `TTFV` | Time-to-first-valid (start-up holdoff) | ≤ 150 µs after enabling or an accepted `clear_fault` while enabled at `f_s` = 8.0 MHz (`data_valid` low until the start-up test passes and one conditioner block is ready) | — |
| `RATE` | Conditioned throughput | ≥ 2.0 Mbit/s sustained at the conditioned port (`tt`, 1.2 V, 25 °C, `f_s` = 8.0 MHz, `data_ready` high) | ≥ 10 Mbit/s (`f_s` = 40 MHz, inside `f_s,max`) |
| `INJ` | Injection-locking / supply-ripple resilience | With ±30 mV sinusoidal `VDD` ripple at the specified sweep points from 10 kHz to 200 MHz (including dense sets around harmonics and sub-harmonics of order ≤ 16), the H-RAW floor holds or the first health-test trip gates conditioned output within 2048 samples | — |
| `PWR` | Active power (`tt`, 25 °C, 1.2 V) | ≤ 1.0 mW with `enable` high, rings running, 50 fF loads, conditioned stream flowing | ≤ 0.4 mW |
| `AREA` | Area (block bounding box) | ≤ 0.04 mm² | ≤ 0.02 mm² |
| `AREA-EFF` | Area efficiency (layout economy) | `klt economy`: `bbox_tightness` = 1.0; `dead_margins_um` ≤ 5 µm on every edge; largest single empty region ≤ 10 % of the bounding box; utilization ≥ 0.40; `economy-review` verdict `pass` | utilization ≥ 0.60 |
| `IF` | Interface | 32-bit valid/ready conditioned stream; raw tap never gated; sticky `fault` with source bits; on-demand test; loads per "External boundary" | — |
| `PDN` | Digital partition power delivery (T1 item 11) | All three reads of `flow/README.md` pass on the routed digital partition: `power.pdn: true` in the P&R response, `power_connectivity.status: "match"` in a gate-level `klt lvs`, and a `klt erc` supply read with one island per supply and zero `missing_tie` | — |
| `CORNERS` | PVT and statistical corner matrix | 45 analog PVT points crossed with all instantiated passive settings, three paired digital Liberty corners, mismatch Monte Carlo ≥ 1000 draws per selected tuple (fixed and lowest-margin tuples from the full screen), transient noise ≥ 8 runs per binding analog tuple | — |

Ratification is a merged PR. A separate EE reviewer and a separate market
reviewer, neither the author of the PR or of the design, read centrally
pinned instructions and record their reviews against the PR's current head;
the operator then ratifies, and the `2am/ratification` status turns green.
The review instructions are not stored in this repo, and a new push to the
PR starts the reviews over. A row that a measurement shows cannot be met
moves by a superseding decision record, never by an edit.

## Repo layout

```
design/        schematics (xschem)
flow/          synthesis + place-and-route (Yosys, OpenROAD)
layout/        physical verification (DRC/LVS) + its tooling; artifact locations set by the adopted flow
measurements/  silicon characterization (empty until tape-out)
rtl/           Verilog sources
signoff/       block manifest graded by `klt signoff` against the T1 evidence tiers
sim/           analog testbenches + PVT corner results
spec/          ratified spec + decision records
verification/  cocotb testbenches
```

## License

Apache License 2.0 — see [LICENSE](LICENSE).

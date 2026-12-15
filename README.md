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
Design stage: spec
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

**Just opened, specification phase.** Nothing is designed yet, nothing has been
taped out, and nothing has been measured.

**Not being built yet:**
- **Full cryptographic DRBG / AES-CTR post-expander.** Provides the physical noise source, digitized raw-entropy tap for SP 800-90B assessment, continuous health tests, and lightweight conditioning core (`sigchip` / `crypto-rot` own higher-level CSPRNG protocols).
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

## Target specification (DRAFT — engineering to ratify, see issue #1)

| Parameter | Target | Stretch |
|---|---|---|
| Supply (`VDD`, `sg13_lv` CMOS) | 1.2 V ± 10% across `-40 °C` to `125 °C` | — |
| Raw min-entropy (`H_min` per raw bit, stochastic noise model) | ≥ 0.50 bits/sample across worst-case PVT and mismatch | ≥ 0.75 bits/sample |
| Conditioned output min-entropy | ≥ 0.99 bits/bit with raw bypass tap preserved for SP 800-90B testing | — |
| Online health tests (NIST SP 800-90B §4.4) | Hardware Repetition Count Test (`RCT`) and Adaptive Proportion Test (`APT`) + startup holdoff + sticky fault flag | — |
| Conditioned throughput | ≥ 2.0 Mbps at 1.2 V (`tt`) | ≥ 10 Mbps |
| Injection-locking / supply-ripple resilience | Passes health and entropy floor under ±30 mV sinusoidal `VDD` injection | — |
| Active power (`tt`, 25 °C, 1.2 V) | ≤ 1.0 mW | ≤ 0.4 mW |
| Area | ≤ 0.04 mm² | ≤ 0.02 mm² |

Issue #1 takes this target spec through review. A separate EE reviewer and a
separate market reviewer, neither the author of the PR or of the design, read centrally pinned
instructions and record their reviews against the PR's current head; the
operator then ratifies, and the `2am/ratification` status turns green. The
review instructions are not stored in this repo, and a new push to the PR
starts the reviews over.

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

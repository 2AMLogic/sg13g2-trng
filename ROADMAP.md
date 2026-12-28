# Roadmap

sg13g2-trng is an open-source canary block: a true random number generator on the IHP SG13G2 open PDK (`sg13_lv`, 1.2 V), designed and verified by AI agents through klayout-tools and the open-source flow ([`README.md`](README.md), [`CLAUDE.md`](CLAUDE.md)). It is driving toward T1 (sim-validated): all 11 items of the klayout-tools design-evidence-tier checklist passing for this mixed-signal block, as tracked in #4 and graded from [`signoff/block-manifest.json`](signoff/block-manifest.json), with each row of [`spec/target-spec.md`](spec/target-spec.md) either met by a recorded result or moved by a superseding decision record. Every klayout-tools gap the work hits is filed against the tool, which is the canary's job.

Status as of 2026-12-22, `main` @ `88a476b`. This file orders the work. It is not evidence and it ratifies nothing: the specification of record is [`spec/target-spec.md`](spec/target-spec.md) under [`DR-0001`](spec/decision-records/DR-0001-target-spec.md), and the evidence of record is the append-only records under `sim/*/records/`, `verification/records/` and the committed `klt` reports in `flow/`. `WORK_PLAN.md` is a generated snapshot of the tracker, not direction.

## Where it stands

The README status fence reads `Design stage: schematic-sim` and `Area (measured, post-layout): not yet measured`. No performance row is met, and nothing has been laid out, taped out or measured in silicon.

Done and recorded on `main`:

- **Spec.** `DR-0001` is a partial ratification (#1): seven rows are `RATIFIED (scope)` (`VDD`, `ENT-SRC` topology, `COND`, `HT` structure, `IF`, `PDN`, `CORNERS`) and ten stay `PROPOSED` (`H-RAW`, `RAW-TAP`, `H-COND`, `HT-FA`, `TTFV`, `RATE`, `INJ`, `PWR`, `AREA`, `AREA-EFF`) until revision-linked DUT benches exist ([`spec/target-spec.md`](spec/target-spec.md) "Row status").
- **Harness and CI.** The sim harness, the SG13G2 binding, reproducible mismatch seeding and the `klt sim` batch backend (#3, #8, #9); CI runs the digital smoke, the unit tests, repo hygiene and the signoff grader (#2, #15 via PR #16).
- **Digital RTL.** Health tests, the CRC-32 128:32 conditioner and the digital top, each checked against a normative Python model from cocotb with planted-fault negative controls (#3, #23, #29; [`rtl/README.md`](rtl/README.md)).
- **Digital flow.** `trng_digital` synthesized to `sg13g2_stdcell` (940 instances, 17,387.09 µm², at the in-file defaults `N = 3`, `K = 4`) and timed at the three paired corners at 8 MHz with zero setup or hold violations, as a pre-layout netlist estimate (#36, #39). All 11 gate-level bench cases applicable to that netlist passed. The other two need an earlier liveness retrip than those parameters allow. Issue #42 covered zero-delay functional simulation and left formal equivalence and timing-annotated (SDF) simulation outside its scope ([`flow/README.md`](flow/README.md)).
- **Digital signoff citations.** [`signoff/block-manifest.json`](signoff/block-manifest.json) declares the spec's partition boundary and cites, for the digital partition only, an attestation of the three RTL files and the synthesized netlist (T1 item 1) and the three-corner STA report beside a `klt functional-verification` report of the digital bench's 13 cases (item 5), each pinned to its envelope's input hash. Both digital rows grade `met`. Item 5 is provisional while the performance rows are `PROPOSED`, and both records are evidence at the bench's `N = 3`, `K = 4` but not at one configuration: the STA report times the netlist at `C_LIVE = 1076` on every ring, and the functional report runs the RTL at the bench's `C_LIVE = (1076, 639, 87)` ([`signoff/README.md`](signoff/README.md)).
- **Repository hygiene.** Item 10 grades `met` for both partitions. Both cite the same attestation of the README, licence, CI workflow and repository hygiene check. With digital items 1 and 5, the pinned grader reports 4 of 22 rows met on 2026-12-28 ([signoff results](signoff/README.md)).
- **Analog characterization, three fixed tuples only.** The candidate starved ring's jitter-energy constant `a` (11.1 to 11.5) and `E_cycle` (8.8 to 14.6 fJ) with calibrated transient noise and a noise-off control (#24; [`sim/jitter-energy/records/`](sim/jitter-energy/records/)); the candidate sampler's paired setup and hold and resolution window `A_s`, with the sizing law's `T₀ ≥ 2·A_s·M` holding at each tuple (#31; [`sim/sampler-aperture/records/`](sim/sampler-aperture/records/)). Both records are characterization and accept nothing.

Not done:

- 18 of the 22 T1 rows still lack evidence citations. These are the ten analog rows other than item 10 and the eight digital rows other than items 1, 5 and 10 ([`signoff/README.md`](signoff/README.md)).
- The delay cell and the sampler are hand-written SPICE netlists with no xschem schematic and no layout ([`design/README.md`](design/README.md)).
- 42 of the 45 analog PVT points, all mismatch Monte Carlo, the ring count `N`, and every item under "Open items" in the spec except the three-tuple slices of items 1 and 2.
- The table in #4 predates most of the above; its comments carry the corrections.

## Now

No issue is ready or in progress: the tracker holds only #4 (the T1 tracker), #15 (operator-held, see below) and #20 (an automated digest, not work). The work listed under Next has no issue filed yet.

## Next

Ordered by what the spec says gates what. `DR-0001` "Consequences" names the jitter-energy characterization (`a`, `E_cycle`, sampler aperture) as the first bench, and says `N`, the stage count and the ring period stay open until it exists.

1. **Finish the jitter-energy characterization across the full analog grid** (spec open item 1). The committed record covers 3 of the 45 points and omits the `fs` and `sf` process corners. Its result "decides whether the RATE row stands" (`DR-0001` "First-cut sizing").
2. **Sampler evidence beyond the three tuples**: the full grid and local-mismatch Monte Carlo, which [`design/sampler/README.md`](design/sampler/README.md) lists as not decided (spec open item 2). A first mismatch campaign at the three tuples ([record 20261224-195437-57690b9](sim/sampler-aperture/records/20261224-195437-57690b9.md), 20 draws per tuple) found the window's width unchanged within the search step, its centre shifted by tens of picoseconds between draws, the sizing law holding at every draw, and 9 of 120 searches outside the search grid; it is characterization and leaves this item open. The search now follows a window past its grid within the measured clearance to both neighbouring edges and the exported waveform, and fits the spread of the resolved windows with confidence intervals and a tail check (#104, [`sim/harness/README.md`](sim/harness/README.md)). The same 20 seeds run again with that search ([record 20261228-054700-9dd76f9](sim/sampler-aperture/records/20261228-054700-9dd76f9.md)) resolve all 120 draw searches, none at the limit: the nine are found one widening round past the grid, a few to 31 ps beyond its edge, and the 111 earlier windows and draw-set digests reproduce. The centre's fitted sigma is 16 to 31 ps per tuple and direction, the widest union window 33, 85 and 19 ps, and the sizing law holds at every draw (smallest `T₀ / (2 · A_s)` 17.1, 11.7 and 19.1 against 1.5). The 200-draw campaign still waits on the batch fleet, whose shared budget refused it during #104; it too is characterization and leaves this item open.
3. **Mismatch Monte Carlo and the entropy-binding corner** under the `CORNERS` row: at least 1000 draws per selected tuple; the binding corner is expected at `mos_ss` / +125 °C / 1.08 V and is confirmed or moved by the campaign (spec open item 3).
4. **Choose `N` and the per-ring liveness cutoffs** once the sampler aperture and per-ring entropy evidence are available (spec open items 2 and 9). The RTL's `N = 3` and `C_LIVE = 1076` are bench values. Regenerate the digital flow records at the chosen parameters, since area depends on `N`: the netlist, the STA report and the functional-verification report, then re-mint the item 1 attestation and move the manifest's pins ([`signoff/README.md`](signoff/README.md)). Run each of the two previously inapplicable gate-level cases only if the selected cutoffs allow its required retrip during the re-run window ([`flow/README.md`](flow/README.md), [gate-level bench](verification/README.md#gate-level-run-of-the-digital-bench)).
5. **Measure the 8 MHz `RATE` floor** in gate-level simulation at nominal conditions. Hold `data_ready` high, count accepted words over at least 10⁶ sample periods, and report words/s and bit/s against the 2.0 Mbit/s floor. The corresponding measurement at 40 MHz is the 10 Mbit/s stretch target ([target spec, `RATE` row](spec/target-spec.md)).
6. **Keep citing committed `klt` envelopes in the signoff manifest** as each lands, pinning `content_hash`. The manifest cites digital items 1 and 5 and repository hygiene (item 10) for both partitions ([`signoff/README.md`](signoff/README.md)).

## Later

- xschem schematics for the delay cell and the sampler, then layout, `klt drc` and `klt lvs` (T1 items 1 to 4 in #4); the README ladder's next stage is `layout-DRC-LVS-clean`.
- Place-and-route of the digital partition with a `power` block, and the three-read `PDN` closure: `power.pdn`, gate-level LVS `power_connectivity`, and `klt erc` on routed supplies and body ties ([`flow/README.md`](flow/README.md) "Structural power delivery"; spec open item 4).
- Post-layout RC-extracted verification and the characterization report (T1 items 7 and 8), and the `AREA` and `AREA-EFF` rows read from the composed GDS.
- The end-to-end bench for ring start-up, CRC reset, crossings and sustained handshakes (spec open item 11), the `INJ` supply-ripple sweep with its locked-oscillator negative control, and loaded `PWR`.
- `H-COND`: the block entropy bound and a measured `h′` from the SP 800-90B §6 estimators on conditioned streams (spec open item 10).
- A costed estimate of a vetted conditioner in `sg13g2_stdcell`, for the `H-COND` stretch only (spec open item 7).

## Blocked and waiting

- **#15, required CI check on `main`**: the workflow half merged in PR #16. What remains needs a repository administrator to require the check `Syntax, unit tests, repo hygiene and signoff manifest` and record the enforcement evidence on the issue. No Builder PR can finish it. T1 item 9 rests on it (#4).
- **Ratifying the ten Proposed performance rows**: waits on revision-linked DUT benches per row, then a ratifying PR with the EE and market reviews and the operator's ratification ([`CLAUDE.md`](CLAUDE.md)). T1 items 5 to 8 cannot pass against a ratified spec until then (#4).
- **The `H-RAW` verdict, `Q_H₀`, `f_s,max` and the rate table**: wait on a conditional min-entropy bound for the sampled-XOR topology valid at low `Q` (spec open item 8) and on the calibration error of the switched-cell noise equivalent (spec open item 12). Until both close, simulated jitter is an estimate and the entropy figures are planning estimates.
- **Statistical closure of the transient-noise trials**: `trnoise` exposes no seed on the pinned ngspice build, so no trial can be replayed and cross-run independence is unverified (spec open item 5). Fresh-process trials are reported as characterization until that closes.
- **The `HT-FA` latch interval and any continuous-band `INJ` claim**: wait on arguments not yet made (spec open item 13).
- **#4 itself** stays `loom:blocked` until all 11 T1 items pass.

## Not planned

- A full cryptographic DRBG or AES-CTR post-expander; the integrator supplies the DRBG ([`README.md`](README.md) "Not being built yet").
- A side-channel power/EM shielding ring beyond clean differential and substrate isolation rules (same section).
- The alternatives `DR-0001` considered and set aside: XOR of the ring outputs ahead of one sampler, metastability as the primary source, direct thermal-noise amplification, von Neumann conditioning, a lightweight cryptographic extractor, a vetted conditioner now, and lowering the `RATE` row before measurement.
- Relaxing a ratified row to make a result pass. A row that measurement shows cannot be met moves by a superseding decision record, never by an edit ([`CLAUDE.md`](CLAUDE.md)).
- Extra registers or FIFO depth: the two-word FIFO and the port list are frozen, and changing them is a spec change with an `AREA` consequence (`DR-0001` "Consequences").

## Open direction questions

1. The jitter-energy record reports 12 to 13 rings "for the floor" at each ring's measured power, while the `HT` row's 2⁻⁴⁰ block false-alarm budget is stated for `N ≤ 6` and the RTL is built at `N = 3`. Is a ring count above 6 acceptable, with the `HT` and `HT-FA` arithmetic re-derived by a superseding record, or should the delay cell be re-sized first to bring `N` down? The issue #67 sweep (2026-12-24; its jitter-energy records are under `sim/jitter-energy/records/`) measured four cells at the three fixed tuples: a three-stage ring of the committed cell needs 3 to 4 rings where the committed cell needs 12, but loaded by the candidate sampler it reaches only 80 to 87 % of VDD, so no aperture is measured for it. [`DR-0002`](spec/decision-records/DR-0002-starved-ring-resize.md) is proposed and not ratified; the question stays open until it is.
2. Should the full 45-point jitter-energy grid be run on the current candidate cell as it stands, or is the candidate expected to change (stage count, starve length) before that campaign is spent on it? `DR-0002` (proposed) says the candidate is expected to change and the grid should wait for a three-stage cell with an output stage; until it is ratified, item 1 under Next stands as written.
3. IHP-Open-PDK v0.4.0 exists and the repo pins v0.3.0 (spec open item 6). Is the pin bumped before layout work starts, or held through T1?
4. Is the comparison between the custom sampler and the library flip-flop `sg13g2_dfrbp_1` wanted? The spec leaves it "open pending equivalent paired timing evidence", and the sampler note declines to evaluate it.
5. Does this block stop at T1 (sim-validated), or is silicon in scope? The README ladder ends at `silicon` and `measurements/` is "empty until tape-out", but nothing here says whether a tape-out is planned.

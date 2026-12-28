# signoff

`block-manifest.json` is the block manifest that `klt signoff --manifest`
grades against the klayout-tools design-evidence tiers (the T1 checklist).

CI renders it on every pull request, merge-queue candidate and push to
`main`, with the exact `klt` commit pinned in `layout/toolchain.json`
(`klt_install`). The same check runs locally from `sim/`:

```sh
python3 -m harness.signoff_check
```

**Rendered state** (2026-12-28, `klt` `0.10.6.dev12+g7e828bd94292`).
The grader reports `tier: null` with 9 of 22 T1 rows met, grader exit 3.
Digital items 1, 2, 3, 4, 5, 7, 10 and 11 and item 10 of the analog partition
are `met`; the other 13 rows are `unmet` / `no_evidence`. Exit 3 is the
honest verdict of a block that is not at T1 yet, and CI accepts it as such
rather than as a failure; CI separately requires the item 10 attestation to
match. The gate also requires the report to carry the partition boundary
the manifest declares, at the top level and on every digital and analog T1
row, and names it in its one-line verdict. Every T1 row must name one of
those two partitions: a row with no partition, or an unknown one, fails the
gate rather than escaping the check, since nothing would then say which
silicon a credited row covers.

## The partition boundary

`partition_boundary` restates the spec's "Partition boundary"
([`spec/target-spec.md`](../spec/target-spec.md#external-boundary-components-and-load-model)):
the analog partition is the N ring oscillators with their starve bias, the
N per-ring sampler cells and the XOR that combines the sampled ring bits;
the digital partition runs from the `clk`-synchronized `raw_bit` register
onward, through the synchronizers, the health tests, the conditioner, the
FIFO and the streaming handshakes. `N + 1` bits cross each sample clock,
the combined `raw_bit` and each ring's own `ring_bit[i]`. The grader
reports the declaration and grades nothing on it; it is here so a reader
of the report can tell which evidence covers which silicon. It stays valid
while `N` is open, since it names no ring count.

## What is cited

Every citation pins its envelope's `provenance.input.content_hash`, so the
grade compares each envelope with the revision it was produced from. Which
of those revisions the grader re-hashes itself, and which it leaves to the
freshness commands, is listed per key here and spelled out under "What the
grade catches" below.

| Key | Evidence | Pin | Freshness |
|---|---|---|---|
| `1.digital` | `item1-digital-attestation.json`, produced by `klt signoff --attest 1` over `item1-digital-inventory.json`: the three RTL files of `rtl/` as the sources and `flow/trng_digital_synth.v` as the one derived netlist, whose freshness command is the netlist's documented `klt synthesize --check --skip-deck --netlist` | the combined digest of the five bound members (the sources, the netlist and the inventory) | the grader re-hashes every member on every grade |
| `2.digital` | `item2-digital-attestation.json`, produced by `klt signoff --attest 2` over `flow/par/route/trng_digital.gds`, the routed stream of the place-and-route record ([`flow/README.md`](../flow/README.md), "Place-and-route") | the stream's own hash | the grader re-hashes the stream on every grade; `klt signoff --attest 2 --check`, re-derived in CI by `verification/tests/test_signoff_evidence.py` |
| `3.digital` | `flow/par/drc.json`, `klt drc --deck sg13g2` on that stream: `status: clean`, 0 violations over 60 rules ("The DRC coverage gaps" below) | the GDS | the grader re-hashes the GDS; the report's own bytes are bound by `flow/par/record.json` (`flow/par/check_record.py`, CI: `verification/tests/test_par_evidence.py`) |
| `4.digital` | `flow/par/lvs.json`, `klt lvs` of the router's gate-level netlist against its as-built Verilog: `status: match`, `power_connectivity.status: match` | the gate-level netlist `flow/par/route/trng_digital.gate.spice` | the grader re-hashes the layout netlist and the reference; the report's bytes as for item 3 |
| `5.digital` | `flow/sta-report.json` (the three-corner STA of that netlist, [`flow/README.md`](../flow/README.md)) beside `flow/functional-verification-report.json` (the digital bench's 13 cases on the RTL through the pinned `klt`, at other liveness cutoffs than that netlist's: "Item 5 is provisional" below) | each envelope's own input hash: the netlist for STA, the bench top and the two RTL sources for functional verification | `klt sta --check` and `klt functional-verification --check`, re-derived in CI by `verification/tests/test_signoff_evidence.py` |
| `7.digital` | `flow/par/sdf-sim-slow.json`, the digital bench on the routed netlist with slow-corner SDF annotated: 11 of the 11 applicable cases, `annotated: true`, `partial: true` ([`flow/README.md`](../flow/README.md), "Delay-annotated simulation", which lists the dropped SDF entries). Conditional arc delays are not fully represented and timing checks are dropped, so setup and hold rest on the STA report | the report's input hash over the bench top, the routed netlist and the two cell-model files | the grader does not re-hash it (`input_verified: null`); `flow/par/sdf-record.json` binds the inputs, SDF and reports, re-derived in CI by `verification/tests/test_signoff_evidence.py` |
| `10.analog`, `10.digital` | [Item 10 attestation](item10-attestation.json) over the shared [hygiene inventory](item10-inventory.json) | the inventory's raw-byte digest | CI runs `klt signoff --attest 10 --check`, which compares the README, licence and workflow digests and reruns `python3 -m harness.repo_hygiene` from `sim/` |
| `11.digital` | the list `flow/par/erc.json` (the supply and tie read on the GDS), `flow/par/par.json` (the `power` block of the route) and `flow/par/lvs.json` (the `power_connectivity` verdict), all three needed ([`flow/README.md`](../flow/README.md), "Structural power delivery") | each envelope's own input hash: the GDS for ERC, the synthesis netlist for the place-and-route response, the gate-level netlist for LVS | as for items 3 and 4; the ERC spec, which the grader re-reads, by its content hash |

Item 1 (digital) is `met` because the attestation passed 5 of 5 checks: three
sources present, the netlist present and its freshness command exit 0. The
envelope binds its whole input set, so an edit to any of those five files is
caught by the next grade without re-running the attestation. The analog
partition's design sources, the hand-written SPICE netlists under `design/`,
are not attested: the attestation's own description says so.

Item 5 (digital) is `met` because the STA report closes at its three declared
corners and the functional-verification report passes on its own counts with
no test failed or skipped.

Items 2, 3, 4 and 11 (digital) are `met` on the place-and-route record of
issue #80, at the parameters of every other digital citation (`N = 3`,
`K = 4`; "Item 5 is provisional" below):

- Item 2 because the attestation passed 3 of 3 checks: the stream loads in
  KLayout, its one top cell `trng_digital` has a non-empty bounding box, and
  the database unit `0.001 µm` is on grid. Those checks say the committed
  file is a readable layout and nothing about what is drawn in it: what is
  drawn is the business of items 3, 4 and 11. The grader also compares the
  attested stream with the physical reports of its own partition, so a DRC
  or ERC report that hashed another stream turns this row `unmet` /
  `layout_stream_mismatch`.
- Item 3 because the DRC report's own status is `clean` with 0 violations.
  The grader grades that status alone and quotes the deck's coverage beside
  it; the checklist makes disclosing the gaps the claim's duty, which is
  the next section.
- Item 4 because the LVS compare matched on signals (`status: match`, 0
  errors) and its power half matched too (`power_connectivity.status:
  match`: 7,659 instances, `VDD` and `VSS`, 0 findings). The compare carries
  four warning-severity records and no error, each a disclosed
  transformation rather than a defect: the two filler circuits
  `SG13G2_FILL_1` and `SG13G2_FILL_2`, whose every pin is a power pin, were
  pruned from the layout side before comparing
  (`topology.power_only_pruned`); the reference's ports `raw_valid` and
  `raw_bit`, each declared through a plain `assign` alias, were joined onto
  the nets `enable` and `raw_s` (`topology.reference_port_alias_joined`,
  two records); and 63 top-level pins were anchored by name
  (`topology.top_level_pins_anchored`).
- Item 11 because each of its three parts holds. The ERC run found no
  connectivity finding, resolved `VDD` and `VSS` to one island each, and
  checked `erc.missing_tie` for both ties the spec declares, `nwell_vdd`
  and `psub_vss`. The place-and-route response states `power.pdn: true` on
  a tapless library (`power.tapless: true`, `tapcell_master: null`), with
  straps on `Metal1`, `TopMetal1` and `TopMetal2`, each named in the ERC
  spec's stackup. The LVS report's `power_connectivity.status` is `match`.
  The report's `power_delivery` block states what the verdict rests on:
  `psub_vss` is listed under `ties_checked_by_well_assertion`, a weaker
  claim than a tap read from a drawn well: its spec entry declares no well
  layer (`well_layer: null`) and derives the substrate as the complement of
  the drawn NWell (`well_complement_of: ["31/0"]`), and
  `common_native_substrate: true` asserts that the taps outside drawn wells
  reach one native body, `vsubs`, since `sg13g2_stdcell` draws no deep
  n-well. The substrate path of `erc.supply_short` rests on the same
  assertion (`substrate_continuity.by_assertion: true`). The ERC run was
  made with `--findings-only` and no `--pdk`, so its antenna half did not
  run and the envelope's own `status` is `not_checked`; `erc_status`, the
  connectivity roll-up, is `clean`, and item 11 grades the supply rules
  under it, not `status`.

### The DRC coverage gaps

Item 3's own text requires the claim to enumerate the known gaps of the deck
its `clean` was measured inside, not to leave them behind the word. Quoted
from `flow/par/drc.json` `coverage`: the deck is klt's curated `sg13g2`
deck, not IHP's signoff deck.

- `deck_scope` (25), the chapters of the foundry DRM the deck transcribes:
  `Act`, `Cnt`, `Cont upper-landing containment (curated)`, `Gat`, `M1`,
  `M2`, `M3`, `M4`, `M5`, `MIM`, `NW`, `Offgrid`, `TM1`, `TM2`, `TV1`,
  `TV2`, `V1`, `V2`, `V3`, `V4`, `pSD`,
  `Via1 upper-landing containment (curated)`,
  `Via2 upper-landing containment (curated)`,
  `Via3 upper-landing containment (curated)`,
  `Via4 upper-landing containment (curated)`.
- `layers_in_stream_without_rules` (7), drawn in this stream and carrying no
  rule in the deck: `8/2`, `8/25`, `10/2`, `10/25`, `134/2`, `134/25`,
  `189/4`.
- `rules_skipped` (8), carried by the deck and not evaluated in this run,
  each for want of geometry it applies to (`inapplicable`,
  `no_applicable_geometry`): `metal5.enclosing.mim.1`,
  `mim.enclosing.topvia1.1`, `nwell.enclosing.nactiv.1`,
  `nwell.enclosing.nactiv.dig.1`, `nwell.enclosing.nactiv.hv.1`,
  `nwell.space.nactiv.1`, `nwell.space.nactiv.dig.1`,
  `nwell.space.nactiv.hv.1`.
- `unchecked_rules` (7), known to the deck and not checked by this engine:
  `Cnt.g1`, `Cnt.g2`, `NW.b1`, `pSD.c`, `pSD.c1`, `pSD.d`, `pSD.d1`. `NW.b1`
  (the 1.80 µm minimum PWell width between nWells of different nets) is
  net-aware and the engine has no net-aware spacing check; only the
  geometric `nwell.space.1` (0.62 µm) ran.
- `unmodeled_rules` (46), listed in the envelope and modelled by neither the
  deck nor the engine: the latch-up rules `LU.a`, `LU.c`, `LU.c1`, `LU.d`,
  `LU.d1`; the metal rules `M1.c1`, `M1.d` to `M1.f`, `M2.c` to `M2.f`,
  `M3.c` to `M3.f`, `M4.c` to `M4.f`, `M5.c` to `M5.f`; the pad rules
  `Pad.a1`, `Pad.aR`, `Pad.bR`, `Pad.d`, `Pad.d1R`, `Pad.dR`, `Pad.gR`,
  `Pad.jR`, `Pad.kR`; and the via rules `V1.b1`, `V1.c1`, `V2.b1`, `V2.c1`,
  `V3.b1`, `V3.c1`, `V4.b1`, `V4.c1`.
- No density rule. The deck carries none, and `flow/par/par.json` records
  `coverage.density_compliance.status: unsupported`: "metal density rules
  are not evaluated by place-and-route; a zero route_drc_violation_count
  does not imply density compliance". No metal fill is inserted either
  (`coverage.metal_density_fill`).
- One `implant_warnings` record, for the cell `trng_digital`: "Gate-crossed
  Activ inside NWell has source/drain area without pSD (14/0) or nSD (7/0).
  Check the PMOS implant. Curated well enclosure checks use the drawn
  implants." It is a disclosure from the curated deck, not a violation,
  and it has not been resolved here: no PMOS implant check was made, and
  whether it follows from `sg13g2_stdcell` (whose cells, the ERC spec's own
  comment records, draw no n+ implant because n+ is the default doping) or
  from this route has not been established.

Two limits of the LVS row belong beside these. The reference
`flow/par/route/trng_digital.v` is the router's as-built netlist, so item 4
says the layout matches what the router produced from
`flow/trng_digital_synth.v`; nothing cited here shows that as-built netlist
equivalent to the synthesis netlist (the equivalence record of
[`flow/README.md`](../flow/README.md) proves the synthesis netlist against
the RTL, not the as-built one against it). And device bodies are not
verified: the cells are abstracted and `body_verification.status` is
`unchecked`, so the compare says nothing about the bodies either way.

### Item 5 is provisional

The checklist's own note on this item says both artifacts "require the spec
table itself to be ratified: verdicts against a draft spec are provisional by
construction." The performance rows of [`spec/target-spec.md`](../spec/target-spec.md)
remain `PROPOSED` under DR-0001's partial ratification, so this `met` is
provisional until they are ratified, and it claims no row.

It is also evidence at bench parameters, and its two citations are not runs
of one configuration. `N = 3`, `K = 4`, `W = 1024`, `C_RCT = 87` and
`C_APT = 828` are common to both, the in-file defaults of
[`rtl/README.md`](../rtl/README.md). The per-ring liveness cutoffs `C_LIVE`
(ring 0, ring 1, ring 2) are not:

| Citation | What was run | `C_LIVE` | Where it is recorded |
|---|---|---|---|
| `flow/sta-report.json` | three-corner timing of the netlist `flow/trng_digital_synth.v`, synthesized at the in-file defaults | `(1076, 1076, 1076)` | `parameters: {}` in `flow/synthesize-report.json`, and `parameters.C_LIVE` of that netlist's gate-level record `verification/records/20261228-194229-6b840763.json` |
| `flow/functional-verification-report.json` | the bench's 13 cases on the RTL, elaborated with the smoke bench's `digital` overrides | `(1076, 639, 87)` | the report's `environment.env.TRNG_DIGITAL_C_LIVE` and its packed `environment.parameters.C_LIVE` |

The qualification length is `L = 1076` in both. Two of the 13 cases,
`test_block_fault_acceptance_trace` and `test_raw_tap_is_never_gated`, need
a ring whose cutoff is shorter than `L`, so they cannot be driven at the
timed netlist's cutoffs ([`verification/README.md`](../verification/README.md#gate-level-run-of-the-digital-bench),
"The netlist's own parameter set"). The two halves of item 5 therefore do
not meet on one elaboration: the functional report ran nothing on the
netlist that was timed, and the shorter cutoffs it exercises were never
synthesized or timed. The netlist's own functional run is its gate-level
record, 11 of the 13 cases passed with those two recorded as not
applicable; it is not a `klt` envelope and the manifest does not cite it.

All of these are bench parameters. `N`, the window `W` and the cutoffs are
not ratified numbers, and `N` and the per-ring cutoffs wait on the analog
characterization (`K = 4` is the ratified scope of the spec's `COND` row).
The STA report and the functional-verification report must both be
regenerated, and the netlist re-attested and every pin in the manifest
moved, when `N` is chosen.

The layout evidence of items 2, 3, 4 and 11 is at the same `N = 3`, `K = 4`
and must be regenerated with them. `python3 flow/par/run.py` repeats the
route from the netlist, so it runs after synthesis and produces a new GDS
with new DRC, LVS, ERC and place-and-route reports; the item 2 attestation
is then re-minted over that GDS, and the pins of all four layout rows move
with the new envelopes. The die and core area the route reports
(46,868 µm² and 42,424 µm², [`flow/README.md`](../flow/README.md)) are at
`N = 3` too, and the `AREA` rows are not read from them.

## Reproducing and re-checking

Every command runs from the repository root with the pinned build:

```sh
KLT_INSTALL=$(python3 -c 'import json; print(json.load(open("layout/toolchain.json"))["klt_install"])')
klt() { uvx --from "$KLT_INSTALL" klt "$@"; }

klt signoff --manifest signoff/block-manifest.json                 # exit 3, tier null, 8/22
klt signoff --attest 1 --inventory signoff/item1-digital-inventory.json \
    --check signoff/item1-digital-attestation.json                 # exit 0: match
klt signoff --attest 2 --input flow/par/route/trng_digital.gds \
    --check signoff/item2-digital-attestation.json                 # exit 0: match
klt signoff --attest 10 --inventory signoff/item10-inventory.json \
    --check signoff/item10-attestation.json                        # exit 0: match
klt synthesize flow/synthesize-request.json \
    --check flow/synthesize-report.json --skip-deck --netlist flow/trng_digital_synth.v
klt functional-verification flow/functional-verification-request.json \
    --check flow/functional-verification-report.json               # exit 0: match
python3 verification/functional_verification.py --write-report     # the bench and its control, re-run
python3 flow/par/check_record.py                                  # the four layout rows' reports, exit 0
```

`klt sta flow/sta-request.json --check flow/sta-report.json` is the STA
report's own freshness check; it needs the PDK's Liberty decks.
`python3 flow/par/run.py` is the one command that regenerates the layout
rows' whole record ([`flow/README.md`](../flow/README.md), "Place-and-route").

To regenerate the digital item 1 and item 2 attestations after a bound file
changes, run

```sh
klt signoff --attest 1 --inventory signoff/item1-digital-inventory.json \
    -o signoff/item1-digital-attestation.json
klt signoff --attest 2 --input flow/par/route/trng_digital.gds \
    -o signoff/item2-digital-attestation.json
```

then copy the printed `manifest entry` into `evidence["1.digital"]`, or
`evidence["2.digital"]`, of the manifest. The envelope is written only when
every check passes. The pins of items 3, 4 and 11 are the
`provenance.input.content_hash` of each cited report, copied from the
regenerated `flow/par/*.json`.

For an intentional hygiene change, regenerate item 10 from the repository root
with the same pinned build and review the changed checks.

```sh
klt signoff --attest 10 --inventory signoff/item10-inventory.json \
    -o signoff/item10-attestation.json
```

Copy the printed manifest entry into both `evidence["10.analog"]` and
`evidence["10.digital"]`. When only a listed file changes, the envelope
records its new digest under `attestation.checks` and the inventory pin
stays the same. Re-run the item 10 check and the manifest grade above.

## What the grade catches, and what it leaves to the checks

The manifest grade and the `--check` commands answer different questions,
and the record should not overstate the first.

- **Item 1 is gated by the grade alone.** The grader re-hashes each bound
  member at every grade, and a member that is not tracked by git grades
  `unverifiable_provenance`, so the attested files must be committed before
  the row can be `met`.
- **Item 5 is not.** In the pinned build a `klt sta` citation whose netlist
  no longer re-hashes reports `input_verified: false` and stays `met`, and a
  `functional-verification` citation is compared with its recorded digest
  only. Editing the netlist, the RTL, the bench top or the request leaves
  item 5 `met` under `klt signoff --manifest`. Freshness for that row rests
  on the two `--check` commands above, which exit 3 `drifted` on such an
  edit, and on `verification/tests/test_signoff_evidence.py`, which CI runs
  on a cold checkout with no `klt` and which re-derives the same digests.
- **Item 2 is gated by the grade alone**, like item 1: the grader re-hashes
  the attested stream at every grade, and it compares that stream with the
  DRC and ERC reports the partition cites, so an edited GDS turns the row
  `unmet` / `stale_evidence` and an attestation of another stream
  `unmet` / `layout_stream_mismatch`. `klt signoff --attest 2 --check`
  reports the drift of the envelope itself.
- **Items 3, 4 and 11 are not, and not uniformly.** The grader re-hashes the
  input each cited envelope names (`input_verified: true` for the GDS under
  DRC and ERC and the gate-level netlist under LVS) and the LVS reference
  (`reference_drift`), so an edited GDS, gate-level netlist or reference
  turns a row `unmet` / `stale_evidence`. But an edited GDS leaves items 3
  and 11 `met`, since their pins still agree with their envelopes' own
  records and only item 2's bound stream fails; an edited gate-level
  netlist leaves item 11 `met` while item 4 falls; and the
  `place-and-route` response's input is not re-hashed at all
  (`input_verified: null`). A cited report edited in place changes nothing
  either: with a newline appended to `drc.json`, `lvs.json`, `erc.json` or
  `par.json` all four rows stay `met`. Freshness for these rows rests on
  `flow/par/check_record.py`, which binds every report by SHA-256 in
  `flow/par/record.json` and each report's recorded hashes to the committed
  artifacts (CI: `verification/tests/test_par_evidence.py`), and on
  `verification/tests/test_signoff_evidence.py`, which re-derives every
  pin, every named input's hash and the record binding on the same cold
  checkout.

## Negative controls

On 2026-12-28, the `Re-check item 10 (repo hygiene)` CI step and the pinned
manifest grader gave these results on the item 10 branch based on `3af71b6`.

| Input | CI item 10 re-check | Item 10 grade (both partitions) | Overall grade |
|---|---|---|---|
| Committed hygiene files | `match`, exit 0, all four checks passed | `met` | 4/22, exit 3 |
| One newline appended to `LICENSE` | `drifted`, exit 3, named the `LICENSE` digest | `unmet` / `stale_evidence` | 2/22, exit 3 |

Recorded 2026-12-22 with `klt` `0.10.6.dev12+g7e828bd94292`, each edit made
in a scratch clone of the branch at `928bd2e` and reverted after grading.

| Control | Result |
|---|---|
| Append a newline to each of `rtl/trng_digital.v`, `rtl/trng_conditioner.v` and `rtl/trng_health_test.v` in turn, then `klt signoff --manifest` | item 1 (digital) `unmet` / `stale_evidence`, the edited file named as the stale member and the other four `verified`; 1 of 22 met. Each file moved the row on its own |
| The same on `flow/trng_digital_synth.v` and on the inventory | the same |
| Remove `rtl/trng_health_test.v` from the clone's git index, leaving the file on disk | item 1 (digital) `unmet` / `unverifiable_provenance`, that member `unverifiable`; an attested file must be committed before the row can be `met` |
| The functional-verification request against the smoke bench's `retrip_off_by_one` fault planted in `rtl/trng_digital.v` (`verification/functional_verification.py`, the control half) | exit 3, 12 of 13 cases passed, exactly `test_retrip_on_the_last_rerun_sample_latches_fault` failed at its `retrip_last_sample` assertion, the bench's detection record naming that case and check |
| A newline on the bench top, or another `random_seed` in the request, then `klt functional-verification --check` | exit 3 `drifted`: `environment.sources[0].sha256` with `provenance.input.content_hash`, and `provenance.request_sha256` |
| A newline on the netlist, then `klt sta --check` with the PDK's decks on `PDK_ROOT` | exit 3 `drifted`: `provenance.input.content_hash`; `match`, exit 0, on the unedited tree |
| Array-valued `evidence`, `python3 -m harness.signoff_check --expect-rejected` (CI's own step) | exit 1, no report |

The same edits are pinned against mutated copies of the tree in
`verification/tests/test_signoff_evidence.py`, so CI refuses a checker that
stops catching them.

The controls of the four layout rows, recorded 2026-12-28 with the same
build, each edit made in a scratch copy of `main` at `6670861` (which cites
item 10 on both partitions) carrying the citations of this change, and
reverted after grading. 8 of 22 rows are met before each edit.

| Control | Result |
|---|---|
| Two bytes appended to `flow/par/route/trng_digital.gds`, then `klt signoff --manifest` | item 2 (digital) `unmet` / `stale_evidence`; 7 of 22 met, items 3 and 11 still `met`. `python3 flow/par/check_record.py` exits 1, `record: flow/par/route/trng_digital.gds has changed since the run` |
| The same, then `klt signoff --attest 2 --input flow/par/route/trng_digital.gds --check signoff/item2-digital-attestation.json` | exit 3 `drifted`: `attestation.checks.0.content_hash` and `provenance.input.content_hash`; `match`, exit 0, on the unedited tree |
| A newline on `flow/par/route/trng_digital.gate.spice`, then `klt signoff --manifest` | item 4 (digital) `unmet` / `stale_evidence`; item 11 still `met`. `check_record.py` exits 1 |
| A newline on `flow/par/route/trng_digital.v`, the LVS reference | items 4 and 11 (digital) `unmet` / `stale_evidence`, `detail.reference_drift.state: stale` naming the reference's committed and current hashes. `check_record.py` exits 1 |
| A newline on `flow/par/drc.json`, `lvs.json`, `erc.json` or `par.json` in turn, then `klt signoff --manifest` | nothing changes: 8 of 22 met. `check_record.py` exits 1 on each, `record: <report> has changed since the run` |
| The `content_hash` of `2.digital`, `3.digital`, `4.digital`, or of the `erc.json`, `par.json` or `lvs.json` part of `11.digital`, set to zeros | that row alone `unmet` / `stale_evidence` |
| `par.json` dropped from `11.digital` | item 11 `unmet` / `lvs_supply_unproven` |
| `erc.json` dropped from `11.digital`; `lvs.json` dropped | item 11 `unmet` / `power_delivery_parts_missing`, `detail.power_delivery.missing_parts` naming the dropped part |
| `par.json` cited for `2.digital` | item 2 `unmet` / `wrong_kind` |
| A second stream committed beside the GDS, differing from it by two bytes, with the item 2 attestation and its pin rebound to it | item 2 `unmet` / `layout_stream_mismatch`, its conflicts naming `flow/par/drc.json` (item 3) and `flow/par/erc.json` (item 11); 7 of 22 met |
| Items 3 and 4 keyed bare `3` and `4` instead of `3.digital` and `4.digital` | 9 of 22 met: the analog rows 3 and 4 grade `met` as well, on the digital partition's layout |

The tree edits of this table are pinned against mutated copies in
`verification/tests/test_signoff_evidence.py` too, with no `klt`: the edited
GDS moves items 2, 3 and 11's ERC part; each LVS input moves item 4 and
item 11's LVS part, the reference included, which the grade of item 11 lets
through; an edited cited report fails the record binding and an edited
verdict its own gate; every moved pin, each dropped item 11 part, a spec
whose stackup misses a strap layer, and an attestation of another stream
are each refused.

Two more controls are about what the gates accept from a report, not about
the tree. Replayed 2026-12-22 on the branch at `9bf1300` with the checks
that refuse them:

| Control | Result |
|---|---|
| The pinned grader's own output for this manifest, with `partition` and `partition_boundary` removed from the digital item 5 row, through `harness.signoff_check` | one problem naming that row, `partition None is not one of analog, digital`; the unaltered output passes |
| A functional-verification envelope listing 13 passed cases under counts of 12 passed and 1 failed, through `verification/functional_verification.py --write-report` with `klt` injected | the bench check fails on `failed_count is 1 where the per-test list has 0`, and the report already in place is left untouched |
| The control's envelope with its guarded case `skipped` instead of `failed`, the bench's detection record present | `NOT caught`; a skipped case was not run. The report in place is left untouched |

They are pinned in `sim/tests/test_signoff_check.py` and
`verification/tests/test_functional_verification.py`.

## Adding a citation

Cite an `evidence` entry only for a committed `klt` JSON envelope, pinning
its `content_hash` where the envelope records one. Use `<id>.<analog|digital>`
for each partition the evidence covers: a bare `<id>` key is read by both
partitions' rows, and keyed `3` or `4` it grades the analog partition `met`
on the digital layout. Cite a row only for evidence that covers that
partition, and leave the other analog rows uncited until analog evidence
exists. Item 11 is cited as a list of its parts, one `erc`, one
`place-and-route` and one `lvs` envelope. The manifest format and the exit
codes are documented in klayout-tools
`docs/cli/signoff.md`.

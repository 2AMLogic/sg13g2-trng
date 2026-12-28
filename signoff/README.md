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
The grader reports `tier: null` with 4 of 22 T1 rows met. Digital items
1 and 5 and item 10 on both partitions are `met`. The other 18 rows are
`unmet` / `no_evidence`. CI accepts a valid below-T1 report (grader exit 3)
and separately requires the item 10 attestation to match.
The gate also requires the report to carry the partition boundary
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

Every citation pins its envelope's `provenance.input.content_hash`.

| Key | Evidence | Pin | Freshness |
|---|---|---|---|
| `1.digital` | `item1-digital-attestation.json`, produced by `klt signoff --attest 1` over `item1-digital-inventory.json`: the three RTL files of `rtl/` as the sources and `flow/trng_digital_synth.v` as the one derived netlist, whose freshness command is the netlist's documented `klt synthesize --check --skip-deck --netlist` | the combined digest of the five bound members (the sources, the netlist and the inventory) | the grader re-hashes every member on every grade |
| `5.digital` | `flow/sta-report.json` (the three-corner STA of that netlist, [`flow/README.md`](../flow/README.md)) beside `flow/functional-verification-report.json` (the digital bench's 13 cases on the RTL through the pinned `klt`, at other liveness cutoffs than that netlist's: "Item 5 is provisional" below) | each envelope's own input hash: the netlist for STA, the bench top and the two RTL sources for functional verification | `klt sta --check` and `klt functional-verification --check`, re-derived in CI by `verification/tests/test_signoff_evidence.py` |
| `10.analog`, `10.digital` | [Item 10 attestation](item10-attestation.json) over the shared [hygiene inventory](item10-inventory.json) | the inventory's raw-byte digest | CI runs `klt signoff --attest 10 --check`, which compares the README, licence and workflow digests and reruns `python3 -m harness.repo_hygiene` from `sim/` |

Item 1 (digital) is `met` because the attestation passed 5 of 5 checks: three
sources present, the netlist present and its freshness command exit 0. The
envelope binds its whole input set, so an edit to any of those five files is
caught by the next grade without re-running the attestation. The analog
partition's design sources, the hand-written SPICE netlists under `design/`,
are not attested: the attestation's own description says so.

Item 5 (digital) is `met` because the STA report closes at its three declared
corners and the functional-verification report passes on its own counts with
no test failed or skipped.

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
| `flow/sta-report.json` | three-corner timing of the netlist `flow/trng_digital_synth.v`, synthesized at the in-file defaults | `(1076, 1076, 1076)` | `parameters: {}` in `flow/synthesize-report.json`, and `parameters.C_LIVE` of that netlist's gate-level record `verification/records/20261220-221732-6b840763.json` |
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

## Reproducing and re-checking

Every command runs from the repository root with the pinned build:

```sh
KLT_INSTALL=$(python3 -c 'import json; print(json.load(open("layout/toolchain.json"))["klt_install"])')
klt() { uvx --from "$KLT_INSTALL" klt "$@"; }

klt signoff --manifest signoff/block-manifest.json                 # exit 3, tier null, 4/22
klt signoff --attest 1 --inventory signoff/item1-digital-inventory.json \
    --check signoff/item1-digital-attestation.json                 # exit 0: match
klt signoff --attest 10 --inventory signoff/item10-inventory.json \
    --check signoff/item10-attestation.json                        # exit 0: match
klt synthesize flow/synthesize-request.json \
    --check flow/synthesize-report.json --skip-deck --netlist flow/trng_digital_synth.v
klt functional-verification flow/functional-verification-request.json \
    --check flow/functional-verification-report.json               # exit 0: match
python3 verification/functional_verification.py --write-report     # the bench and its control, re-run
```

`klt sta flow/sta-request.json --check flow/sta-report.json` is the STA
report's own freshness check; it needs the PDK's Liberty decks.

To regenerate the digital item 1 attestation after a bound file changes, run

```sh
klt signoff --attest 1 --inventory signoff/item1-digital-inventory.json \
    -o signoff/item1-digital-attestation.json
```

then copy the printed `manifest entry` into `evidence["1.digital"]` of the
manifest. The envelope is written only when every check passes.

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
for each partition the evidence covers. The manifest
format and the exit codes are documented in klayout-tools
`docs/cli/signoff.md`.

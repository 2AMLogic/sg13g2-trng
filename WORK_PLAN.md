# Work Plan

Backlog snapshot from current GitHub label state, maintained by the Guide role.

The body below is a snapshot of GitHub label state as of the last merged docs-maintenance PR — it may lag live labels until the next one merges. The `_Generated:` stamp at the top of the generated region dates the snapshot; `git log -1 -- WORK_PLAN.md` finds the merge that wrote it.

<!-- Maintained automatically by the Guide triage agent. Manual edits are fine but may be overwritten. -->

<!-- guide:plan-body:start -->
_Generated: 2026-12-25T06:00:17Z (snapshot; compare against live labels)_
## Operator Attention: Merge-Risk-Hold Pileup

Judge-approved PRs under a hold (`loom:blocked` or `loom:operator`) — a human merge decision, or the prerequisite shown, is missing.

_None._

## Very Important

`loom:very-important` (one counts per workspace); every stage takes these first.

_None._

## Important

`loom:important`; taken before unlabelled work.

- **#79**: Measure two output stages for the three-stage l050-3s ring with both cell benches
- **#80**: Place and route trng_digital with a power grid and record the three PDN checks

## Ready

Human-approved issues (`loom:issue`) ready for implementation — excluding held (`loom:blocked`/`loom:operator`/`loom:frozen`), `loom:building`, and issues with an open linked PR (native admission `OPEN_PR`; listed under Issues with Open PRs).

- **#79**: Measure two output stages for the three-stage l050-3s ring with both cell benches
- **#80**: Place and route trng_digital with a power grid and record the three PDN checks
- **#82**: Estimate the area of a serialized AES-CBC-MAC or SHA-3 conditioner in sg13g2_stdcell

## Issues with Open PRs (Not Dispatchable)

`loom:issue` issues an open linked PR already holds — native admission would refuse them (`OPEN_PR`); listed with the PR and its stage, not counted above.

_None._

## In Progress

Issues currently being built (`loom:building`).

_None._

## PRs Awaiting Review

PRs waiting on Judge (`loom:review-requested`).

_None._

## Approved (Awaiting Merge)

PRs that passed review (`loom:pr`); unmarked PRs are queued for Champion auto-merge, PRs marked `*(held …)*` are not (the hold decides).

_None._

## Proposed

Issues carrying `loom:curated`.

- **#15**: CI never runs the digital smoke bench: cocotb/Icarus results are local-only evidence *(curated)* *(held)*
- **#79**: Measure two output stages for the three-stage l050-3s ring with both cell benches *(curated)*
- **#80**: Place and route trng_digital with a power grid and record the three PDN checks *(curated)*
- **#81**: Prove the trng_digital netlist equivalent to its RTL and bind the proof to both hashes *(curated)*
- **#82**: Estimate the area of a serialized AES-CBC-MAC or SHA-3 conditioner in sg13g2_stdcell *(curated)*

## Proposed (Architect / Hermit)

- **#72**: Remove unused bitstream helpers from the analog harness (grade_bits, synthetic stuck_bits and periodic_bits) *(hermit)* *(held)*
- **#84**: Merge the two TraceError classes in sim/harness so run_bench's abort path catches both *(hermit)*

## Epics

_None._

## Backlog Balance

| Bucket | Count |
|------|-------|
| Operator merge-risk holds | 0 |
| Very important | 0 |
| Important | 2 |
| Ready (`loom:issue`, net of holds/building/open-linked-PRs) | 3 |
| In Progress (`loom:building`) | 0 |
| Held, no other bucket | 2 |
| PRs awaiting review | 0 |
| Approved PRs awaiting merge | 0 |
| Curated | 5 |
| Architect / Hermit proposals | 2 |
| Active epics | 0 |
<!-- guide:plan-body:end -->

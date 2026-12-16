# spec

Ratified specification and decision records. Nothing under `decision-records/`
is edited after it is ratified; a change is a new record (see below).

- [`target-spec.md`](target-spec.md) — the partially ratified target specification
  (issue #1): seventeen rows (seven ratified as scope, ten Proposed) with their test condition,
  the external load model, the PVT and statistical corner matrix, the
  physical entropy model and sizing law, and the health-test formulas. No
  row is met — no schematic, testbench or layout of this block exists.
- [`decision-records/DR-0001-target-spec.md`](decision-records/DR-0001-target-spec.md)
  — the first decision record: the entropy-source topology, the physical
  entropy model, the conditioner, the health tests, the rate, power and area
  bounds, the PDK device and metal choices and the corner matrix, with the
  public literature and sibling comparison behind each.

## Decision records

- One file per record, `decision-records/DR-NNNN-<slug>.md`, numbered from
  `0001`. `NNNN` is the next unused number at merge time; re-check the
  directory immediately before opening a PR and after any rebase.
- `DR-NNNN` is the record's permanent identifier. Cite it from issues and
  from `sim/` evidence records by that id, never by its title.
- Status: `proposed` (drafted, not binding), `ratified` (binding),
  `superseded by DR-NNNN`. Ratification is a merged PR: a record opens with
  `Status: proposed`, the status is changed in the ratifying PR before any
  review is requested, and the independent EE and market reviews plus the
  operator's ratification attach to that head.
- Append-only. A ratified record that is wrong or outdated gets a **new**
  record whose Context says what it revises; the old one is never rewritten
  beyond its status and `superseded_by` pointer.
- A record that changes a spec row or bound needs both the EE review and the
  market review; a process record needs only the EE review. The reviewers
  must be distinct, and neither may have authored the PR or the design.
- No later result relaxes a ratified row to make itself pass. A row that
  cannot be met moves by a superseding record that argues it on evidence.

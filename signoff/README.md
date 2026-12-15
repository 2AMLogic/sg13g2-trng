# signoff

`block-manifest.json` is the block manifest that `klt signoff --manifest`
grades against the klayout-tools design-evidence tiers (the T1 checklist).

It starts at the honest state for a repo at the `spec` stage: no evidence
is cited, every T1 item renders `unmet`, the tier is `null`, and the pinned
CLI exits `3`.

CI renders it on every pull request, merge-queue candidate and push to
`main`, with the exact `klt` commit pinned in `layout/toolchain.json`
(`klt_install`). The same check runs locally from `sim/`:

```sh
python3 -m harness.signoff_check
```

Cite an `evidence` entry only for a committed `klt` JSON envelope, pinning
its `content_hash` where the envelope records one. The manifest format and
the exit codes are documented in klayout-tools `docs/cli/signoff.md`.

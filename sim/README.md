# sim

Testbenches and PVT corner results (ngspice). harness/ carries the generic sim-harness-core scaffold (see harness/README.md); testbenches and results are empty until there is something to simulate.

## Checks

CI runs these on every pull request, merge-queue candidate and push to `main`; each is run from this directory.

- `python3 -m harness.repo_hygiene` — repo hygiene: the `README.md` status fence, unfilled FILL placeholder markers in tracked files, and JSON syntax. Standard library only.
- `python3 -m harness.signoff_check` — grades `signoff/block-manifest.json` with the `klt` build pinned in `layout/toolchain.json`. Needs `uvx` and network access.
- `python3 -m unittest discover -s tests -t .` — the unit tests under `tests/`. Standard library only; never runs `klt`.

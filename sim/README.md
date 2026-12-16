# sim

Testbenches and PVT corner results (ngspice). `harness/` carries the generic sim-harness-core scaffold plus this block's SG13G2 binding, estimators and analog smoke (`harness/README.md` → "Block-specific layer" and "Test entry points").

| Path | What it is |
|---|---|
| `pdk.json` | The harness's PDK config: IHP-Open-PDK `ihp-sg13g2`, the `sg13_lv` corner library and the OSDI models its Verilog-A devices load from. `pdk.local.json` (git-ignored) overrides it per machine. |
| `toolchain.json` | The checked pins: PDK release `0.3.0`, ngspice ≥ 46 (the first release that loads the PDK's OSDI models), Python ≥ 3.9. |
| `ro-smoke/` | The smoke fixture: a five-stage `sg13_lv` inverter ring (`deck/`), run at `tt`, `ss` and `tt_mismatch`, with its fixture limits and its seed in `fixture.json`; the `tt_mismatch` point is replayed under that seed and must measure the same period twice. **Fixture values, not ratified spec rows.** |
| `tests/` | Unit tests for the estimators, SG13G2 binding, smoke runner, the seeding path, the `klt sim` batch dispatch, repository hygiene and signoff checks. |

Run `python3 -m harness.smoke` from this directory to exercise the ring with the pinned PDK and an OSDI-capable ngspice.

## Checks

CI runs these on every pull request, merge-queue candidate and push to `main`; each is run from this directory.

- `python3 -m harness.repo_hygiene` — repo hygiene: the `README.md` status fence, unfilled FILL placeholder markers in tracked files, and JSON syntax. Standard library only.
- `python3 -m harness.signoff_check` — grades `signoff/block-manifest.json` with the `klt` build pinned in `layout/toolchain.json`. Needs `uvx` and network access.
- `python3 -m unittest discover -s tests -t .` runs the unit tests without a PDK. The analog smoke's simulator test runs when ngspice is available.

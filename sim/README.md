# sim

Testbenches and PVT corner results (ngspice). `harness/` carries the generic sim-harness-core scaffold plus this block's SG13G2 binding, estimators and analog smoke (`harness/README.md` → "Block-specific layer" and "Test entry points").

| Path | What it is |
|---|---|
| `pdk.json` | The harness's PDK config: IHP-Open-PDK `ihp-sg13g2`, the `sg13_lv` corner library and the OSDI models its Verilog-A devices load from. `pdk.local.json` (git-ignored) overrides it per machine. |
| `toolchain.json` | The checked pins: PDK release `0.3.0`, ngspice ≥ 46 (the first release that loads the PDK's OSDI models), Python ≥ 3.9. |
| `ro-smoke/` | The smoke fixture: a five-stage `sg13_lv` inverter ring (`deck/`), run at `tt`, `ss` and `tt_mismatch`, with its fixture limits and its seed in `fixture.json`; the `tt_mismatch` point is replayed under that seed and must measure the same period twice. **Fixture values, not ratified spec rows.** |
| `jitter-energy/` | The jitter-energy bench: `testbench/bench.json` (the three fixed tuples, the noise settings, the checks and the re-sizing candidates of issue #67) with three stimulus fragments (`cell.sp`, `ring.sp`, `ring_startup.sp`); the design netlist it measures is `design/starved-ring/sro_ring.sp`, or with `--candidate` one of the cells in its `candidates` table. Each run appends a record to `records/` with its bundle under `corners/<record-id>/` (decks and logs in `units/`, edge times and the structured results in `evidence/`). **Characterization only: no spec row is checked or claimed.** |
| `sampler-aperture/` | The sampler-aperture bench: `testbench/bench.json` (the three fixed tuples, the clock boundary, the sweep grid and the checks) with four stimulus fragments (`ring.sp`, `bare.sp`, `load.sp`, `static.sp`); the design netlists it measures are `design/sampler/sampler.sp` and `design/starved-ring/sro_ring.sp`. Each run appends a record to `records/` with its bundle under `corners/<record-id>/` (decks and logs in `units/`, the sweep points and windows in `evidence/`). **Characterization only: no spec row is checked or claimed.** |
| `tests/` | Unit tests for the estimators, SG13G2 binding, smoke runner, the seeding path, the `klt sim` batch dispatch, the jitter-energy and sampler-aperture estimators and benches, repository hygiene and signoff checks. |

Run `python3 -m harness.smoke` from this directory to exercise the ring with the pinned PDK and an OSDI-capable ngspice. Run `python3 -m harness.jitter_energy` to characterize the starved ring's jitter-energy constant `a` and per-cycle energy `E_cycle` at the three fixed tuples (a multi-deck phase goes to the batch fleet as one `klt sim` request; `--no-write` records nothing).
Run `python3 -m harness.sampler_aperture` to characterize the sampler cell's paired setup and hold, its resolution window `A_s`, its energy and the loaded ring period `T_0` at the three fixed tuples (the same fleet routing; `--no-write` records nothing). `--mismatch` runs the bench's mismatch mode instead (issue #68): seeded local-mismatch draws of the sampler's devices, each window found by a bracketing search, with a mismatch-off control and an `mm_ok = 0` negative control.

## Checks

CI runs these on every pull request, merge-queue candidate and push to `main`; each is run from this directory.

- `python3 -m harness.repo_hygiene` — repo hygiene: the `README.md` status fence, unfilled FILL placeholder markers in tracked files, and JSON syntax. Standard library only.
- `python3 -m harness.signoff_check` — grades `signoff/block-manifest.json` with the `klt` build pinned in `layout/toolchain.json`, and refuses a report that does not carry the manifest's declared partition boundary or has a T1 row naming neither partition. Needs `uvx` and network access.
- `python3 -m unittest discover -s tests -t .` runs the unit tests without a PDK. The analog smoke's simulator test runs when ngspice is available.

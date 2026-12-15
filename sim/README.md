# sim

Testbenches and PVT corner results (ngspice). `harness/` carries the generic sim-harness-core scaffold plus this block's SG13G2 binding, estimators and analog smoke (`harness/README.md` → "Block-specific layer" and "Test entry points").

| Path | What it is |
|---|---|
| `pdk.json` | The harness's PDK config: IHP-Open-PDK `ihp-sg13g2`, the `sg13_lv` corner library and the OSDI models its Verilog-A devices load from. `pdk.local.json` (git-ignored) overrides it per machine. |
| `toolchain.json` | The checked pins: PDK release `0.3.0`, ngspice ≥ 46 (the first release that loads the PDK's OSDI models), Python ≥ 3.9. |
| `ro-smoke/` | The smoke fixture: a five-stage `sg13_lv` inverter ring (`testbench/`), run at `tt`, `ss` and `tt_mismatch`, with its fixture limits in `fixture.json`. **Fixture values, not ratified spec rows.** |
| `tests/` | Hermetic unit tests of the estimators, the SG13G2 binding and the smoke runner. |

```
python3 -m unittest discover -s sim/tests -t sim/tests     # PDK-free
cd sim && python3 -m harness.smoke                          # pinned PDK + OSDI-capable ngspice
```

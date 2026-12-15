# rtl

Verilog sources.

| Module | What it is |
|---|---|
| `trng_health_test.v` | The continuous health tests for the raw tap (NIST SP 800-90B §4.4: Repetition Count Test and Adaptive Proportion Test) with a sticky `fault` flag, and the verification fixture the harness bootstrap checks against `verification/health_model.py` from cocotb (issue #3). |

`C_RCT`, `C_APT` and `W` are `TRNG_HEALTH_*`-define-overridable parameters
whose in-file defaults are the FIXTURE values of
`verification/health_test_fixture.json`, not ratified numbers: issue #1 owns
the entropy assumption, `alpha` and window they derive from. The smoke
(`python3 verification/smoke.py`) passes the fixture's values in as
defines, and `verification/tests/test_health_model.py` fails if the
in-file defaults and the fixture drift apart. Drive the module through
`verification/smoke.py`; see `verification/README.md`.

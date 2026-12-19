# rtl

Verilog sources.

| Module | What it is |
|---|---|
| `trng_health_test.v` | The continuous health tests for the raw tap (NIST SP 800-90B §4.4: Repetition Count Test and Adaptive Proportion Test) with a sticky `fault` flag, and the verification fixture the harness bootstrap checks against `verification/health_model.py` from cocotb (issue #3). |
| `trng_conditioner.v` | The conditioner of row `COND`: the CRC-32 LFSR compressor (polynomial `0xEDB88320`, DR-0001 §5) taking `32 * K` qualified raw samples to one 32-bit word with `K = 4` (128:32), behind a two-word FIFO with the `data` / `data_valid` / `data_ready` handshake and a `flush` restart input. Checked word-for-word against `verification/conditioner_model.py` from cocotb (issue #23). |

`C_RCT`, `C_APT` and `W` are `TRNG_HEALTH_*`-define-overridable parameters
whose in-file defaults are the FIXTURE values of
`verification/health_test_fixture.json`, not ratified numbers: issue #1 owns
the entropy assumption, `alpha` and window they derive from. The smoke
(`python3 verification/smoke.py`) passes the fixture's values in as
defines, and `verification/tests/test_health_model.py` fails if the
in-file defaults and the fixture drift apart. Drive the module through
`verification/smoke.py`; see `verification/README.md`.

`trng_conditioner` is written from the ratified definition and carries no
fixture parameters: `K` is a parameter whose default, 4, is the ratified
scope of row `COND` (`K = 8` is the row's stretch). A block starts only
with an unreserved FIFO slot at the start of the edge and reserves it
until its word is queued; with both slots queued or reserved no new block
takes a sample, and after a dequeue a new block starts on the next
eligible sample. `flush`, a conditioned-path restart sampled on the rising
edge, makes `data_valid` read low on that edge so that no word transfers,
admits no sample, invalidates both slots and clears the CRC state. Drive
the module through `verification/smoke.py`, which builds it twice more
with a planted fault (a wrong polynomial, a missing state clear) and
requires the bench to fail on each.

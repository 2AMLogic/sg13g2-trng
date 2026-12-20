# rtl

Verilog sources.

| Module | What it is |
|---|---|
| `trng_health_test.v` | The continuous health tests for the raw tap (NIST SP 800-90B §4.4: Repetition Count Test and Adaptive Proportion Test) with a sticky `fault` flag, and the verification fixture the harness bootstrap checks against `verification/health_model.py` from cocotb (issue #3). |
| `trng_conditioner.v` | The conditioner of row `COND`: the CRC-32 LFSR compressor (polynomial `0xEDB88320`, DR-0001 §5) taking `32 * K` qualified raw samples to one 32-bit word with `K = 4` (128:32), behind a two-word FIFO with the `data` / `data_valid` / `data_ready` handshake and a `flush` restart input. Checked word-for-word against `verification/conditioner_model.py` from cocotb (issue #23). |
| `trng_digital.v` | The digital partition of rows `IF` and `HT`: the two-flop synchronizers of the `N + 1` partition crossings behind the never-gated `raw_bit` / `raw_valid` tap, the raw RCT, the reference-inclusive APT and one liveness RCT per ring, the start-up qualification, the first-trip flush and requalification, the retrip latch into `fault` / `fault_src[2:0]`, the saturating `trip_count[15:0]`, the host controls (`enable`, `clear_fault`, `test_req`) and `trng_conditioner` behind the block's admission rule. Checked pin for pin, cycle by cycle, against `verification/digital_model.py` from cocotb (issue #29). |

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

The sample crossings are synchronized through two flops. On each rising
edge the current host `enable` determines valid signals and whether a
coincident `clear_fault` initializes diagnostics or requests fresh
qualification. Disable flushes the conditioned path on that edge.

`trng_digital` is parameterized in `N`, `W`, `C_RCT`, `C_APT`, the per-ring
`C_LIVE` (a packed vector, 16 bits per ring, bit 0 ring 0, cutoffs 1 through 65535) and `K`. Its
in-file defaults are the spec's design-point cutoffs -- bench values, not
ratified numbers: `W = 1024`, `C_RCT = 87`, `C_APT = 828` at `H = 0.5` and
`alpha_test = 2^-43`, and `C_LIVE = 1076` at `H_ring = 0.04`, which is
also the qualification length `L = max(W, C_RCT, max C_LIVE)`. `N` and the
per-ring `C_LIVE` are fixed by analog characterization, which is why the
smoke overrides both rather than editing the file. The smoke builds the
module twice, at the design point with `C_LIVE = (1076, 639, 87)` and at a
small second parameter set (`N = 2`, `L = 64`), and three more times with
a planted fault (a re-run that ends one sample early, a first trip that
does not flush, a retrip that does not latch), requiring the bench case
that guards each behaviour to fail at its own assertion.

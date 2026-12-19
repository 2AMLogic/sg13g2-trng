# verification

cocotb testbenches. Recorded results are append-only evidence.

## What is here

| Path | What it is |
|---|---|
| `health_model.py` | Independent reference models for the NIST SP 800-90B §4.4 health tests (`RepetitionCountTest`, `AdaptiveProportionTest`, `HealthMonitor` with the smoke fixture's sticky flags), the cutoff formulas `c_rct` / `c_apt`, and the reproducible fixture streams (`uniform_bits`, `periodic_bits`, `stuck_bits`). Written from the standard's rule. |
| `health_test_fixture.json` | The smoke-only window, assumed min-entropy, `alpha` and cutoffs shared by the reference model and cocotb bench, plus the three streams the bench drives. |
| `health_test/test_health_test.py` | The cocotb bench for `rtl/trng_health_test.v`. Runs only inside a simulator (`verification/smoke.py`); `conftest.py` keeps pytest out of this directory. |
| `conditioner_model.py` | The normative behavioural model of the conditioner (row `COND`, DR-0001 §5): `crc_word`, the known-answer block and word, the reproducible random blocks (`uniform_blocks`), and `Conditioner`, the cycle-level model of sample admission, the two-word FIFO, the handshake and the restart rule. Written from the decision record, sharing no structure with the RTL. |
| `conditioner/test_conditioner.py` | The cocotb bench for `rtl/trng_conditioner.v`, driven with `conditioner_model`. Runs only inside a simulator (`verification/smoke.py`); `conftest.py` keeps pytest out of this directory. |
| `conditioner/trng_conditioner_bench.v` | The bench top: the conditioner DUT behind a clock and a sample-vector memory, both generated in the simulator. |
| `smoke.py` | The digital smoke runner: compiles the RTL with Icarus, runs both benches and the conditioner's planted-fault negative control, reports JUnit counts. |
| `tests/` | Hermetic unit tests of the models, the fixture and the runner (no simulator needed). |

## The fixture

`rtl/trng_health_test.v` is the verification fixture: a raw-bit input
(`raw_bit`, `raw_valid`), the two continuous health tests, and a `fault`
output (`fault = fault_rct | fault_apt`, sticky until `rst_n`). Its
`C_RCT`, `C_APT` and `W` parameters come from `TRNG_HEALTH_*` defines, whose
in-file defaults equal the fixture JSON (checked by test, the gf180-trng
`RtlDefaultParameterTests` pattern). The smoke passes the fixture's values
in as defines, so one edit of the JSON re-points both the bench and the
models.

The fixture's `fault` latches on the first trip. The
[block fault acceptance trace](../spec/target-spec.md#block-fault-acceptance-trace)
requires output suppression and a FIFO flush on the first trip, with the
block's `fault` latching on a retrip during requalification.

Fixture loading checks the [target specification's APT formula](../spec/target-spec.md#health-test-parameters).
The reference counts as the first match, so the cutoff comes from the tail
of `1 + Binomial(W − 1, 2^(−H))`. For fair IID bits and `W = 1024`, the
cutoff is 575 at α = 2⁻¹⁴ and 626 at α = 2⁻⁴⁰. The committed smoke uses
`H = 0.5` and α = 2⁻²⁰, which give cutoff 793.

The three streams, all reproducible:

| Stream | Shape | What the bench requires |
|---|---|---|
| `healthy` | unbiased IID bits from a SHA-256 counter stream (seeded) | `fault` stays clear across two APT windows |
| `stuck_at` | a tap stuck at 1 | RCT trips on exactly sample `c_rct` (41): the configured boundary, not one sample earlier |
| `biased` | `11111110` repeated: 7/8 ones, longest run 7 | APT trips on accepted sample 906, the 793rd match to the first bit in the 1024-sample window. RCT stays clear |

On every cycle of every stream the DUT's `fault_rct` / `fault_apt` /
`fault` must equal the reference model's state after the same prefix of
samples (`health_model.expected_trace`); the trip-timing assertions are
stated on top of that cycle-exact comparison.

## The conditioner bench

`rtl/trng_conditioner.v` implements row `COND` as DR-0001 §5 defines it:
each block starts from a zero state and shifts 128 qualified raw samples,
oldest first, through the reflected CRC-32 LFSR of polynomial
`0xEDB88320`; the word is the final state, with no final XOR and no bit
reversal. `conditioner_model.py` is the normative model the RTL is checked
against. It shares no structure with the RTL: where the RTL shifts one
sample at a time through a Galois LFSR register and keeps two slot
registers, the model folds a block into the state one octet at a time
through a table derived from the polynomial, and keeps a list of queued
words beside the list of samples of the block being gathered.
`verification/tests/test_conditioner_model.py` grades the model on its
own: the known-answer block returns `0x2275A9DD`, the model agrees with a
literal transcription of the record's recurrence on random blocks, and the
cycle-level model follows the spec's handshake paragraph.

The bench drives the DUT and the model with the same stimulus and requires
identical words and handshake timing:

| Case | What the bench requires |
|---|---|
| known-answer block | Octets `00 01 … 0F`, each least-significant bit first, read back as `0x2275A9DD` on `data` |
| randomized blocks | No fewer than 10⁴ reproducible 128-bit blocks (`uniform_blocks`, seed 23): every RTL word equals the model's word for its own 128 samples |
| block independence | A block reads the same whichever block is gathered before it |
| backpressure | With `data_ready` low, `data` and `data_valid` hold; with both slots queued no new block takes a sample; after a dequeue a new block starts on the next eligible sample |
| flush | A flush on an edge with a word queued and `data_ready` high transfers nothing (`data_valid` reads low on that edge) and the next valid word comes from a block started after the flush, with a whole word queued or a partial block in progress |
| random handshake | 20 000 cycles of random `sample_valid` / `data_ready` / `flush`: `data_valid`, `data` and every transfer equal the model's on every cycle |

The randomized case edges the DUT 1.28 million times. Driving each edge
from Python costs about 57 µs under cocotb 1.9 (the scheduler, not the
signal reads), which made that one case take 84 s. The bench top,
`conditioner/trng_conditioner_bench.v`, therefore generates the clock in
the simulator and holds the samples in a memory loaded from a vector file
the runner writes from `conditioner_model.uniform_blocks`. Both readers
open the vector file by basename from the simulator's build directory.
The bench samples the DUT pins once per block and compares each word
with the model. The whole case takes about 3 s.

**Negative control.** A bench that cannot fail is not evidence, so the
smoke builds the conditioner RTL twice more with a planted fault and
requires the bench to fail on each. The faults are single-site text edits
of the committed RTL (`smoke.PLANTED_FAULTS`; the anchor must occur
exactly once, so an edit can never be a silent no-op):

| Planted fault | Edit | Result |
|---|---|---|
| wrong polynomial | `0xEDB88320` → `0xEDB88321` | all 8 cases fail; the known-answer block reads `0x8222E6FD` |
| missing state clear | the CRC state is not cleared at a block boundary | 5 of 8 cases fail from the second block on; the known-answer and the two flush cases still pass, since a fresh or just-flushed DUT starts from zero |

The randomized case must report a valid RTL word that differs from the
model on the first block for the wrong polynomial and on the second block
for the missing state clear. The runner checks this readback evidence
alongside the JUnit report, which must include every required case and
show no errors or skips. `tests/test_digital_smoke.py` verifies that a
missing vector setup produces a JUnit failure and fails the control.

## Test entry points

From the repository root:

```
python3 -m unittest discover -s verification/tests -t verification/tests   # PDK-free, simulator-free
python3 verification/smoke.py                                              # cocotb + Icarus; no PDK
python3 verification/smoke.py --require-tools --json
```

`tests/` also runs under pytest (`python3 -m pytest verification/tests`).
One test in `tests/test_digital_smoke.py` runs the real benches, the
negative control included, and skips, with a reason, when cocotb or
Icarus is absent; the runner itself skips with `SKIP: cocotb bench --
<what is missing>` and exit 0, or fails with exit 1 under
`--require-tools`. Any failing, erroring or skipped cocotb test fails the
smoke, as does a fixture whose cutoffs disagree with their derivation
formulas or a planted fault the conditioner bench does not catch. Build
artifacts go to `verification/_build/` (git-ignored).

CI runs the bench on every pull request and merge group: the `checks` job
of `.github/workflows/ci.yml` (the check named `Syntax, unit tests, repo
hygiene and signoff manifest`) installs Icarus Verilog and cocotb pinned to
1.9.2 and runs `python3 verification/smoke.py --require-tools`, so there a
missing tool, a failing case or an uncaught planted fault fails that
check instead of skipping. With the tools present, the tool-gated unit
test runs there too. Each run's log prints the versions it used; see
"Versions verified".

## Versions verified

Each configuration below ran the health-test bench's four cases; the
conditioner row also ran the conditioner bench's eight cases and the
planted-fault negative control. The CI row is evidence from the `CI`
workflow itself; the local rows are from a developer host with Icarus
Verilog 13.0 on PATH.

| Where | cocotb | Icarus Verilog | Python | Date | Result |
|---|---|---|---|---|---|
| CI `checks` job, runner image `ubuntu-26.04` | 1.9.2 (pip, pinned) | 12.0 (stable) (apt `iverilog 12.0-3`) | 3.12 | 2026-12-16 | `TESTS=4 PASS=4 FAIL=0 SKIP=0`, [run 49754104151](https://github.com/2AMLogic/sg13g2-trng/actions/runs/49754104151) |
| local | 1.9.2 | 13.0 (stable) | 3.12 | 2026-12-15 | `TESTS=4 PASS=4 FAIL=0` |
| local | 2.0.1 | 13.0 (stable) | 3.12 | 2026-12-16 | `TESTS=4 PASS=4 FAIL=0` |
| local (conditioner, issue #23) | 1.9.2 | 13.0 (stable) | 3.12 | 2026-12-19 | health `TESTS=4 PASS=4 FAIL=0`; conditioner `TESTS=8 PASS=8 FAIL=0`; planted faults caught, `wrong_polynomial` 8 of 8 cases and `no_state_clear` 5 of 8 |
| local, Icarus built from the `v12_0` tag (CI's simulator version) | 1.9.2 | 12.0 (stable) | 3.12 | 2026-12-19 | same result on both benches and both planted faults |
| local (conditioner, issue #23) | 2.0.1 | 13.0 (stable) | 3.12 | 2026-12-19 | same result on both benches and both planted faults |

CI's Icarus Verilog is whatever the runner image's apt repository ships;
it is not pinned. The install step prints the version into every run's
log, so a later run on a newer image is read from its own log, not from
this table.

That a failing bench makes the CI check fail, rather than skip, was
shown by a negative control: with the DUT temporarily built with
`TRNG_HEALTH_C_RCT=42` against the fixture's 41, the smoke step failed
all four cases on the DUT-parameter precondition and the check went red
([run 49754786669](https://github.com/2AMLogic/sg13g2-trng/actions/runs/49754786669)).
The mismatch was reverted; the final head builds the DUT with the
fixture's cutoffs.

Both benches and the runner use only the API cocotb 1.9 and 2.x share
(`Clock(signal, period, "ns")`, `Timer(time, "ns")`, the runner's
`plusargs` and `extra_env`, and the `cocotb.runner` / `cocotb_tools.runner`
`get_runner("icarus")` pair). One cocotb 1.9 detail: `runner.build` takes
an empty `defines` mapping, not `None`.

The one difference that matters is in how the runners render a define:
cocotb 1.9's Icarus runner interpolates it as `-DNAME=<value>`, while
cocotb 2.x's serialises it as a SystemVerilog literal and quotes a `str`.
Before issue #13 was fixed `smoke.py` passed the cutoffs as `str`s, so on
2.0.1 the RTL was built with `C_RCT` equal to the *string* `"41"` -- the
packed ASCII constant 13361 -- and only the healthy case passed, vacuously.
`smoke.py` now passes them as `int`s, and the bench first requires the
DUT's `C_RCT` / `C_APT` / `W` to read back as the fixture's integers, so a
DUT built against any other values fails every case naming them.

On that local host cocotb 2.1's Icarus VPI module could not load (re-observed
2026-12-16): it links against `libvpi_shim.so`, which this Icarus build
does not ship.

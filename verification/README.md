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
| `digital_model.py` | The normative cycle-level model of the digital partition (rows `IF` and `HT`): the synchronizers, the three health tests, the start-up and failure policy, the host controls and the conditioned path's admission rule, composed from `health_model` and `conditioner_model` and written from the spec, sharing no structure with the RTL. Also the reproducible sample streams (`uniform_samples`, `bench_stream`). |
| `digital/test_digital.py` | The cocotb bench for `rtl/trng_digital.v`, driven with `digital_model`: the block fault acceptance trace, the boundary and host-control cases, directed cutoffs, seeded random stimulus and a long randomized stream replayed through the model. Runs only inside a simulator (`verification/smoke.py`); `conftest.py` keeps pytest out of this directory. |
| `digital/trng_digital_bench.v` | The digital bench top: the DUT behind a clock, a sample-vector memory, a periodic consumer stall and a transfer log, all generated in the simulator. |
| `smoke.py` | The digital smoke runner: compiles the RTL with Icarus, runs the four benches and the two planted-fault negative controls, reports JUnit counts. |
| `tests/` | Hermetic unit tests of the models, the fixture, the bench configurations and the runner (no simulator needed). |
| `tests/test_flow_evidence.py` | Cold-start freshness and schema tests for the committed `flow/` synthesis and multi-corner STA records (issue #36). Re-derives in pure Python the hash checks of `klt synthesize --check --skip-deck --netlist` and `klt sta --check` — the three RTL sources, the mapped netlist, each corner's Liberty deck — and checks what the two reports claim: a clean structural verdict with no latch warning, a gate-level `sg13g2_*` netlist whose cell counts match the record, the three paired corners in spec order, finite setup and hold slack, and the `klt` build pinned in `layout/toolchain.json`. Needs no `klt`, Yosys, OpenROAD or PDK; negative controls pin each refusal against a mutated copy of the tree. On a host with the PDK, the recorded deck hashes are also checked against the installed Liberty files. |


## The fixture

`rtl/trng_health_test.v` is the verification fixture: a raw-bit input
(`raw_bit`, `raw_valid`), the two continuous health tests, and a `fault`
output (`fault = fault_rct | fault_apt`, sticky until `rst_n`). Its
`C_RCT`, `C_APT` and `W` parameters come from `TRNG_HEALTH_*` defines, whose
in-file defaults equal the fixture JSON (checked by test, the gf180-trng
`RtlDefaultParameterTests` pattern). The smoke passes the fixture's values
in as defines, so one edit of the JSON re-points both the bench and the
models.

The fixture's `fault` latches on the first trip. The block's own policy --
output suppression and a FIFO flush on the first trip, `fault` latching on
a retrip during requalification, as the
[block fault acceptance trace](../spec/target-spec.md#block-fault-acceptance-trace)
requires -- is `rtl/trng_digital.v`, checked by the digital partition bench
below.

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

## The digital partition bench

`rtl/trng_digital.v` implements the digital partition of rows `IF` and
`HT` (issue #29): from the partition crossings onward. The
XOR-combined raw bit and each ring's sampled bit each pass through a
two-flop synchronizer. The raw tap exposes the last stage, and
`raw_valid` follows the host `enable` pin on the current edge. Host
controls take effect on the rising edge on which they are sampled. On the synchronized samples run a raw RCT,
the reference-inclusive APT and one RCT per ring; the controller qualifies
on `L = max(W, C_RCT, max C_LIVE)` consecutive trip-free samples, flushes
and requalifies on a first trip, latches `fault` and the `fault_src` bits
on a trip that lands inside that re-run, counts first trips in
`trip_count`, and admits samples to `trng_conditioner` only while
qualified and not latched. `digital_model.py` is the normative model it
is checked against. It shares no structure with the RTL: where the RTL
keeps its controller in register decisions inside one clocked block and
its tests in counters, the model is a procedure that evaluates the tests
on the synchronized sample, derives the consumer's view of the edge, and
applies the conditioned path and the control state in a fixed order. The
choices the spec leaves open are fixed in the model's docstring and
graded by `verification/tests/test_digital_model.py` (28 tests stated
from the spec).

The smoke builds the bench twice, with the parameters passed as Icarus
`-P` overrides and read back by the bench, which builds its model from
them. Icarus reports a vector parameter wider than 32 bits through VPI
truncated, so the per-ring cutoffs also reach the bench in
`TRNG_DIGITAL_C_LIVE`; the DUT's derived `L` and `LIVE_MAX` are read back
and must match the model, and each ring's cutoff is checked by its own
directed case. Cutoffs must be in the range 1 through 65535 to fit
in their 16-bit fields.

| Bench | Parameters (bench values, not ratified numbers) | `L` |
|---|---|---|
| `digital` | `N = 3`, `W = 1024`, `C_RCT = 87`, `C_APT = 828` (the spec's design point at `H = 0.5`, `alpha_test = 2^-43`), `C_LIVE = (1076, 639, 87)` (ring 0 at the spec's `H_ring = 0.04`) | 1076 |
| `digital_small` | `N = 2`, `W = 64`, `C_RCT = 20`, `C_APT = 51` at `H = 1`, `alpha_test = 2^-19`, `C_LIVE = (64, 24)` | 64 |

In both, ring 0's liveness cutoff equals the qualification length, so the
bench can drive the spec's boundary case, and another ring's is shorter.
Both parameter sets come from the reference formulas
(`health_model.c_rct` / `c_apt`, `digital_model.c_live`), and the RTL's
in-file defaults are the design point.

The bench drives the DUT and the model with the same stimulus and requires
identical pins on every cycle -- `raw_bit`, `raw_valid`, `data_valid`,
`data`, `fault`, `fault_src`, `trip_count` -- and every transferred word:

| Case | What the bench requires |
|---|---|
| block fault acceptance trace | The spec's trace edge for edge: `data_valid = 0` on the `L` qualification samples, `data_valid = 1` with both words queued, `data_valid = 0` and no transfer on the first-trip edge with two words queued, `trip_count = 1` and no latch through the re-run with `data_ready` high, the retrip on a per-ring liveness RCT latching `fault` with `fault_src = 100` and the count unchanged, the raw tap on every valid sample, the latched flags and count persisting on the first disabled edge, a clear on the first enabled edge preserving the count, a disable with a word queued and ready high suppressing both valid signals and any transfer, and a clear on the first disabled edge zeroing the count |
| first trip on a ready edge | With `data_ready` rising on the first-trip edge and two words queued: `data_valid = 0`, zero transfers, and the first word after recovery a fresh block |
| retrip on the last re-run sample | A ring stopped from re-run sample 1 with `C_LIVE = L` trips on re-run sample `L` and latches; stopped from sample 2 it trips one sample after the re-run passed, which is a first trip |
| single transient trip | No latch after one trip and `L` clean samples; the next word is conditioned from the 128 samples after requalification and leaves on the next edge |
| raw tap never gated | `raw_valid` high and `raw_bit` the synchronized input through start-up, a re-run, backpressure and a latched fault, low on the first disabled edge and high on the first enabled edge; each of the `N + 1` crossings two clocks deep |
| `test_req` / enabled `clear_fault` on a ready edge | The spec's second table for each control: `data_valid = 0` and zero transfers on the control edge with a word queued, FIFO and CRC cleared, qualification pending, the count unchanged, and a fresh block the first word received |
| per-ring liveness cutoffs | Each ring trips on exactly the `C_LIVE[i]`-th equal sample of its own bit, `C - 1` versus `C`, while the raw bit and the other rings toggle |
| RCT and APT cutoffs | The raw RCT on the `C_RCT`-th equal sample and the APT on the `C_APT`-th reference match, `C - 1` versus `C`, without tripping each other |
| `test_req` acceptance rules | Refused inside a trip-triggered re-run and while latched (the following trip is still a retrip), accepted during a plain qualification |
| trip over a coincident clear | A `clear_fault` sampled on a trip's edge is not accepted: the flags stay and the trip does not count; one edge later it is |
| random stimulus | Seeded random streams with degraded stretches and bursts of control pins, in chunks until the stimulus has raised enough first trips, latches, recoveries and words (up to 50 000 cycles) |
| long randomized stream | About 100 000 samples fed from the vector file at the simulator's clock rate with the consumer stalled every eighth clock, replayed through the model: every transferred word and the final registers |

Every directed assertion names its check. **Negative control.** The smoke
builds the digital RTL three more times with a planted fault and requires
the bench case that guards the behaviour to fail *at its own named
assertion*: the case appends `{"case", "check", "detail"}` to a
detections file before raising, and the runner requires a record whose
case and check are the planted fault's. A passing bench, another case or
another assertion failing, a missing record, a compile error, a crash, a
skip or a short run does not count. The three cases are declared
`strict=False`: they read the DUT's own pins and leave the verdict to
their assertions instead of failing on the first edge that differs from
the model.

| Planted fault | Edit | Required failure |
|---|---|---|
| `retrip_off_by_one` | the re-run ends one sample early (`L_LAST - 1`) | `test_retrip_on_the_last_rerun_sample_latches_fault` at `retrip_last_sample`; on the committed design-point parameters every other case still passes |
| `no_first_trip_flush` | a trip no longer flushes the conditioned path | `test_first_trip_on_a_ready_edge_transfers_nothing` at `trip_edge_data_valid` |
| `retrip_does_not_latch` | a retrip no longer sets `fault` | `test_block_fault_acceptance_trace` at `retrip_latches` |

A Python-side toggle per edge costs about 150 µs under cocotb 1.9, so the
directed cases at `L = 1076` take a few thousand edges each, the random
case a few seconds, and the long stream is fed from the simulator as the
conditioner's randomized case is. Both digital builds take about 15 s and
the three planted builds about 30 s; the whole smoke runs in about a
minute.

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

CI runs the benches on every pull request and merge group: the `checks`
job of `.github/workflows/ci.yml` (the check named `Syntax, unit tests,
repo hygiene and signoff manifest`) installs Icarus Verilog and cocotb
pinned to 1.9.2 and runs `python3 verification/smoke.py --require-tools`,
so there a missing tool, a failing case or an uncaught planted fault fails
that check instead of skipping. With the tools present, the tool-gated unit
test runs there too. Each run's log prints the versions it used; see
"Versions verified".

## Versions verified

Each configuration below ran the health-test bench's four cases; the
conditioner rows also ran the conditioner bench's eight cases and its
planted-fault negative control, and the digital partition rows both digital
benches' thirteen cases and both controls. The CI row is evidence from the `CI`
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
| local (digital partition, issue #29) | 1.9.2 | 13.0 (stable) | 3.12 | 2026-12-20 | health `TESTS=4 PASS=4`; conditioner `TESTS=8 PASS=8`; `digital` `TESTS=13 PASS=13`; `digital_small` `TESTS=13 PASS=13`; both planted-fault controls caught, each digital fault at its own named assertion |
| local (digital partition, issue #29) | 2.0.1 | 13.0 (stable) | 3.12 | 2026-12-20 | same result on all four benches and both controls |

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

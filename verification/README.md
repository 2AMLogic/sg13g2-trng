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
| `digital/test_digital.py` | The cocotb bench for `rtl/trng_digital.v`, driven with `digital_model`: the block fault acceptance trace, the boundary and host-control cases, directed cutoffs, seeded random stimulus and a long randomized stream replayed through the model. Runs only inside a simulator (`verification/smoke.py`); `conftest.py` keeps pytest out of this directory. The same module runs on the mapped netlist through `gate_level.py` (below). |
| `digital/trng_digital_bench.v` | The digital bench top: the DUT behind a clock, a sample-vector memory, a periodic consumer stall and a transfer log, all generated in the simulator. Built with `-DTRNG_DUT_NETLIST` it instantiates the parameterless netlist instead of the RTL. |
| `digital/digital_cases.py` | Which cases of the digital bench a parameter set can exercise, with the reason for each it cannot (`inapplicable`), and the constant the raw-tap case is built on. Imported by the bench and by the gate-level runner; needs no cocotb. |
| `smoke.py` | The digital smoke runner: compiles the RTL with Icarus, runs the four benches and the two planted-fault negative controls, reports JUnit counts. |
| `gate_level.py` | The gate-level runner: compiles the digital bench with `flow/trng_digital_synth.v` and the `sg13g2_stdcell` Verilog cell models instead of the RTL, after binding the netlist to its synthesis record and the cell models to the pinned PDK release; runs every case the netlist's parameter set can exercise and two planted netlist faults, and appends a JSON record. |
| `throughput/trng_throughput_bench.v` | The throughput bench top: the netlist behind a clock whose period is a parameter (125 ns or 25 ns), a sample-vector memory, a consumer that holds `data_ready` high or withdraws it for the negative control's stretch, and a cycle-stamped transfer log. |
| `throughput/test_throughput.py` | The cocotb bench of the throughput count. Feeds the vector stream, then reads the final registers, ready counters and accepted handshake count. Runs through `verification/throughput.py` inside the simulator. `conftest.py` keeps pytest out of this directory. |
| `throughput.py` | The throughput runner: the `RATE` row's count of accepted words over ≥ 10⁶ sample periods with `data_ready` high on the mapped netlist at 8 MHz and 40 MHz, after the gate-level runner's binding checks; replays the model, compares every transfer cycle for cycle, runs the stalled negative control and appends a JSON record. |
| `functional_verification.py` | The `klt functional-verification` runner: writes the vector file the committed request `flow/functional-verification-request.json` names, runs the digital bench through the `klt` pinned in `layout/toolchain.json` with cocotb from the pin's own extra, requires every case to be listed once as passed under counts that are the tally of the per-test statuses, runs the smoke bench's `retrip_off_by_one` planted-fault control as the same request on a scratch tree and requires its guarded case to be listed as failed with every other case passed, and with `--write-report` writes a passing run's envelope to `flow/functional-verification-report.json`. |
| `records/` | Append-only gate-level records, one JSON file per run, named `<UTC stamp>-<netlist hash prefix>.json`: what was simulated (hashes, parameter set, PDK release, tool versions) and the result per case. |
| `records/throughput/` | Append-only throughput records of `throughput.py`, named the same way: the stream, the window and the start-up interval, each clock period's accepted words and rate beside the row's bounds, the control, the hashes and the tool versions. |
| `tests/` | Hermetic unit tests of the models, the fixture, the bench configurations and the runners (no simulator needed). |
| `tests/test_gate_level.py` | Hermetic unit tests of the gate-level runner: the netlist binding against a mutated copy of the tree, the PDK resolution against a temporary install, every verdict path against an injected simulator result, the planted faults' anchors, the committed record against the committed tree. |
| `tests/test_throughput.py` | Hermetic unit tests of the throughput runner: the plan against the model and the conditioner's own function, the rate reading at the bounds' exact boundary, every verdict path against an injected simulator result (a dropped, corrupted or delayed word, a short log, a trip, a withdrawn `data_ready`, a wrong build, a control caught or not), each refusal and skip, and the committed record against the committed tree and the two READMEs that cite it. |
| `tests/test_flow_evidence.py` | Cold-start freshness and schema tests for the committed `flow/` synthesis and multi-corner STA records (issue #36). Re-derives in pure Python the hash checks of `klt synthesize --check --skip-deck --netlist` and `klt sta --check` — the three RTL sources, the mapped netlist, each corner's Liberty deck — and checks what the two reports claim: a clean structural verdict with no latch warning, a gate-level `sg13g2_*` netlist whose cell counts match the record, the three paired corners in spec order, finite setup and hold slack, and the `klt` build pinned in `layout/toolchain.json`. Needs no `klt`, Yosys, OpenROAD or PDK; negative controls pin each refusal against a mutated copy of the tree. On a host with the PDK, the recorded deck hashes are also checked against the installed Liberty files. |
| `tests/test_functional_verification.py` | Hermetic unit tests of the `klt functional-verification` runner: the vector file is the bench's own stream and clears the stale outputs, the pinned `klt` is invoked with its own cocotb extra and without `PYTHONPATH`, the control is the same request on a tree holding the planted DUT, every verdict path against an injected `klt` result (a bench that fails, is cut short or skips a case; a control that passes, fails elsewhere, skips its guarded case or fails without its named assertion; either report with counts that are not the tally of its per-test statuses, a case listed twice or a status `klt` does not report), the report written only on a pass and left in place by each of those refusals, the committed request naming exactly what the runner stages, and the committed report passing the runner's own check. |
| `tests/test_par_evidence.py` | The committed place-and-route record under `flow/par/` (issue #80), judged by `flow/par/check_record.py` with no `klt`, OpenROAD or PDK: every SHA-256 in `flow/par/record.json`, every hash each report states about its own input, the power grid, the LVS signal and power verdicts, the ERC ties and islands, the DRC status and the three-corner post-route STA, with each refusal pinned against a mutated copy of the tree. |
| `tests/test_signoff_evidence.py` | Cold-start freshness and schema checks for the citations in `signoff/block-manifest.json`: the declared partition boundary and digital-only keys; the item 1 attestation's five bound members re-hashed with `klt`'s combined set digest and the item 2 attestation bound to the committed routed GDS; the two item 5 envelopes pinned to their recorded input hashes — the STA report over the committed netlist with every corner closed, the functional-verification report whose source and request digests, per-source hashes, counts, 13 cases and `digital` parameter set re-derive from the committed tree —; the item 7 citation of the delay-annotated run of the routed netlist, bound with both corners and the corrupted-delay control by `flow/par/sdf-record.json`; and the place-and-route citations of items 3, 4 and 11, each report bound by `flow/par/record.json`, passing the record checker's own gate, and pinned to an input hash that re-derives from the committed GDS, gate-level netlist, as-built reference or synthesis netlist, item 11 citing one envelope of each of its three kinds with an ERC spec whose stackup covers the PDN's straps, and the stream item 2 attests being the one the DRC and ERC reports ran on. Also `signoff/README.md` stating, per citation, the liveness cutoffs the records carry and the DRC coverage gaps, LVS warnings and limits the cited envelopes record. Needs no `klt`, cocotb or simulator; negative controls pin each refusal against a mutated copy of the tree. |
| `tests/test_power_activity_evidence.py` | The committed switching-activity power record under `flow/par/power/` (issue #132), judged by `flow/par/power_activity.py --check` with no `klt`, OpenROAD, Icarus or PDK: every SHA-256 the summary binds, each sim request and report against the netlist's monitor and the committed SDF, each `klt sta` request regenerated from the activity files and compared with the engine's pin overrides, the model's words against the window, the hand switching sum, both controls' directions and the breakdown, with each refusal pinned against a mutated copy of the record. |
| `tests/_evidence_helpers.py` | Digest, strict-JSON, comparison and report-editing helpers shared by the evidence test modules. Not a test module; `gate_level.py` does not import it. |
| `tests/_netlist_pdk_fixtures.py` | The netlist and PDK fixtures shared by the gate-level and throughput test modules above: the six files the netlist binding reads, a temporary PDK install with the release marker and the two cell models, a `which` that finds every tool, and the `klt`/`vvp` version output. Not a test module; the runners do not import it. |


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

## Gate-level run of the digital bench

`flow/trng_digital_synth.v` is the digital partition mapped onto
`sg13g2_stdcell` (`flow/README.md`). `python3 verification/gate_level.py`
compiles the digital partition bench above — the same `test_digital.py`
and `trng_digital_bench.v` — with that netlist and the library's Verilog
cell models in place of `rtl/trng_digital.v`, and requires every case the
netlist's parameter set can exercise to pass. It is a zero-delay functional
simulation: the cell models' `specify` blocks are compiled and not timed,
and no SDF is annotated.

Before anything is compiled, the run binds what it will simulate and refuses
(exit 3, no simulator started) on any mismatch:

- the netlist's SHA-256 equals `netlist_sha256` in
  `flow/synthesize-report.json`, the three RTL sources still hash to the
  record's `provenance.input.content_hash`, and the record's `parameters`
  and `defines` are empty, so the netlist was synthesized at the in-file
  defaults;
- those defaults, read from the committed RTL, equal `digital_model.DEFAULTS`
  — `N = 3`, `W = 1024`, `C_RCT = 87`, `C_APT = 828`, `C_LIVE = 1076` on
  every ring, `K = 4`, so `L = 1076` — the parameter set the bench builds its
  model from;
- the netlist's cell inventory equals the record's
  `instance_counts_by_type`, `sg13g2_dfrbpq_1` is its only sequential cell,
  and every one of its 214 instances resets on `rst_n`;
- the cell models come from the pinned IHP-Open-PDK release (`pdk_version`
  of `sim/toolchain.json`), resolved as `flow/README.md` resolves the
  Liberty decks: `SG13G2_PDK_PATH` names the variant directory, `PDK_ROOT`
  the root holding it, else `klt pdk find --pdk ihp-sg13g2`.

**Reset and X.** Every state bit of the netlist is a `sg13g2_dfrbpq_1`
with `RESET_B` wired to `rst_n`, which the run checks on the netlist itself,
so the bench's existing reset (`rst_n` low across one rising edge, released
on the falling edge before the first driven edge) defines them all and no
gate-level reset sequence was added. The bench refuses an X or Z on any pin
it compares, and the two cases that check the synchronizers also read the
netlist's `raw_s` and `ring_s` wires, so a passing run is a run with no X or
Z on any compared pin on any driven edge.

**The netlist's own parameter set.** With `C_LIVE = 1076` on every ring,
`L` equals each ring's liveness cutoff. A retrip *inside* the `L` re-run
samples then needs a ring held from the first re-run sample, which trips on
the last; `test_retrip_on_the_last_rerun_sample_latches_fault` covers that
and passes. The two cases that need the trip earlier cannot be driven at
this parameter set: the bench reports them (`digital_cases.inapplicable`),
the runner does not run them, and the record carries each with the bench's
reason. The RTL bench runs both with its `C_LIVE = (1076, 639, 87)`
override, which was not synthesized.

| Not applicable at the netlist's parameter set | Why |
|---|---|
| `test_block_fault_acceptance_trace` | its retrip lands inside the re-run only on a ring with `C_LIVE < L` |
| `test_raw_tap_is_never_gated` | it holds a ring from re-run sample 5 and needs the trip before the re-run of `L` samples passes |

Every other case must be present and passed: one that is missing, skipped,
failed or errored fails the run, and so does an inapplicable case that ran.
The case selection reaches cocotb 1.9 through `TESTCASE` and cocotb 2.x
through `COCOTB_TEST_FILTER`, so on 1.9 the inapplicable cases are absent
from the JUnit report and on 2.x they are listed as skipped; the runner
accepts either.

**Negative control.** Two single-site edits of the netlist, planted in a
copy under the build directory, must each fail the bench *at their named
assertion*: the case's `{"case", "check"}` detection record must be the
planted fault's. A compile error, a crash, a short run or a failure
elsewhere does not count, and `tests/test_gate_level.py` pins each of those
paths with an injected result.

| Planted netlist fault | Edit | Required failure |
|---|---|---|
| `restart_trip_input_stuck_at_0` | in `sg13g2_or4_1 _501_` (the restart OR), `.C(_184_)` → `.C(1'b0)`: a first trip no longer restarts the block | `test_first_trip_on_a_ready_edge_transfers_nothing` at `trip_edge_data_valid`: the first-trip edge presents the stale queued word and transfers it |
| `fault_latch_set_input_stuck_at_1` | in `sg13g2_o21ai_1 _736_` (the `fault` latch's next state), `.B1(_279_)` → `.B1(1'b1)`: a retrip no longer sets `fault` | `test_retrip_on_the_last_rerun_sample_latches_fault` at `retrip_last_sample`: `fault_src` reads `100` but `fault` stays 0 |

**Recorded result** (`records/20261228-204829-6b840763.json`, 2026-12-28,
issue #113): `pass`, on the bench top with its 125 ns clock and falling-edge
feed: 11 of 11 applicable cases, 2 not applicable, both planted faults
caught. It is the current record. It supersedes
`records/20261228-194229-6b840763.json`, the same run before a correction to
a comment in the bench top changed that file's hash. The one below was made
with the earlier bench sources.

**Earlier result** (`records/20261220-221732-6b840763.json`, 2026-12-20;
netlist sha256 `6b840763…`; cell models `sg13g2_stdcell.v` `9c91c531…` and
`sg13g2_udp.v` `5491a3ed…` of `ihp-sg13g2` release 0.3.0; Icarus Verilog
13.0, cocotb 1.9.2, Python 3.12.3): `pass`. 11 of the 13 cases passed —
1,597,560 ns of simulated time, of which the random case is 30,005 cycles
and the long stream 101,163 samples — 2 are recorded as not applicable, and
both planted faults were caught at their assertions. Icarus printed 68
`sorry: ifnone with an edge-sensitive path is not supported` notices and no
other diagnostic: timing paths of the cell models' `specify` blocks, which
a zero-delay run does not use. The run, the two planted copies included,
takes under a minute on that host.

Records are append-only: `--record DIR` writes
`DIR/<UTC stamp>-<netlist hash prefix>.json` and refuses to overwrite, so a
new run is a new record. `tests/test_gate_level.py` checks the newest
record against the committed tree with no tools: it is a passed run of the
committed netlist's hash, names both cell-model hashes and the tool
versions, covers all 13 cases, caught both faults at their assertions, and
was made with the committed bench, models and runner. What the record does
not show is SDF-timed simulation and the two inapplicable cases;
`flow/README.md` says the same beside the synthesis record.

## Equivalence of the netlist to the RTL

`python3 verification/equivalence.py --write-record` proves the netlist
against the RTL with `klt equiv`'s `yosys-sequential` engine. The verdict on
the committed netlist is **equivalent** (308 of 308 `$equiv` cells proven).
`tests/test_equivalence_evidence.py` binds that record to the RTL, netlist
and request with no tools. `flow/README.md`, "Equivalence to the RTL", has
the coverage, the negative controls and the limits of the proof.

## Sustained throughput on the netlist (the `RATE` row's count)

The `RATE` row's test condition asks for a count of accepted words over
≥ 10⁶ sample periods with `data_ready` high at 8 MHz (40 MHz for stretch),
by gate-level simulation of the digital partition. `python3
verification/throughput.py` takes it on the same netlist and cell models as
the gate-level run, after the same binding checks and refusals (exit 3, no
simulator started), and appends a record under `records/throughput/`.

- **Stimulus.** A healthy pseudorandom stream (`digital_model.uniform_samples`,
  seed 47047: the raw bit and the three ring bits, every bit fair and
  independent) fed from a reset release on every cycle, `data_ready` high
  throughout, once at a 125 ns clock and once at 25 ns. The bench top
  `throughput/trng_throughput_bench.v` generates the clock at the period the
  runner passes and writes a cycle-stamped transfer log; the cocotb case
  `throughput/test_throughput.py` feeds the stream and checks only what it
  can see by itself — the vector memory sized to the stream, the measured
  clock period, the whole stream fed, the stall applied — then reads back
  the final registers, ready counters and the number of accepted handshakes.
  The runner checks the log length against that independent count in all
  three runs.
- **Window.** The model's first accepted word fixes it: the window opens the
  sample period after that word and spans 7813 blocks of 128 samples,
  1,000,064 sample periods, the smallest whole number of blocks that is at
  least 10⁶, and the stream ends on its last cycle. The start-up interval —
  the sample periods through the first accepted word — is reported apart
  from the window. Fed from a reset, the core counts the two idle samples
  the crossings hold before the first fed one, so with `L = 1076` the first
  word is accepted on cycle 1204 and the interval is 1205 sample periods.
- **Verdict.** The runner replays `digital_model` once on the same stream
  with `data_ready` high (the model is cycle-level, so both clock periods
  and the control share one replay) and requires every transfer of each run
  to equal the model's on the same cycle, the final registers to be the
  model's with `fault` low and `trip_count` 0, and the netlist to have seen
  `data_ready` high on every fed cycle. Each window's words/s and bit/s are
  then read beside the row's 2.0 Mbit/s floor and 10 Mbit/s stretch — a
  reading, whatever it comes to, not a verdict. The comparison with each
  bound is exact, because one word per 128 samples lands on the floor at
  8 MHz and on the stretch at 40 MHz exactly, where a rounded quotient could
  fall either side.
- **Negative control.** A third run of the same build with the consumer's
  `data_ready` withdrawn for 4000 fed cycles from the middle of the window.
  That is longer than the two-word FIFO and the gathering block absorb (three
  blocks), so the conditioner stops admitting samples and words the model
  accepts in the window go missing. The control is caught only when the
  transfers before the stall equal the model's, the full transfer log agrees
  with the bench's handshake count, and at least one window word is missing.
  The comparison reports a missing word on the cycle where the model
  expected it. The bench must also complete successfully, apply the requested
  stall and finish with the fault registers clear.

**Recorded result** (`records/throughput/20261222-112809-6b840763.json`,
2026-12-22; netlist sha256 `6b840763…`; cell models `sg13g2_stdcell.v`
`9c91c531…` and `sg13g2_udp.v` `5491a3ed…` of `ihp-sg13g2` release 0.3.0;
Icarus Verilog 13.0, cocotb 1.9.2, Python 3.12.3): `pass`.

| Clock period | Accepted words | words/s | bit/s | Beside the row's bounds | Start-up interval |
|---|---|---|---|---|---|
| 125 ns (8.0 MHz) | 7813 in 1,000,064 sample periods (0.125008 s) | 62,500 | 2,000,000 | floor 2.0 Mbit/s, met exactly; stretch not | 1205 sample periods, 150.6 µs |
| 25 ns (40 MHz) | 7813 in the same 1,000,064 cycles (0.0250016 s) | 312,500 | 10,000,000 | floor met; stretch 10 Mbit/s, met exactly | 1205 sample periods, 30.1 µs |

In each run all 7814 transfers — the first word and the window's 7813 —
equal the model's cycle for cycle, the run ended with `fault` low and
`trip_count` 0, and the netlist saw `data_ready` high on all 1,001,269 fed
cycles. The control stalled for 4000 cycles starting at cycle 501,237.
The first missing transfer was at cycle 501,300. The control logged all
7784 accepted handshakes, with 30 of the model's 7813 window words missing.

**What the record is not.** A zero-delay functional count at `N = 3`: the
cell models' `specify` blocks are compiled and not timed, and no SDF is
annotated, so the 25 ns run shows nothing about timing at 40 MHz — the
netlist has been timed only at 8 MHz. The rate is the digital partition's
conditioning cadence of one 32-bit word per 128 samples multiplied by the
sample clock, on a healthy pseudorandom stream, not on a simulation of the
entropy source, and the parameter set is the in-file defaults (bench
values, not ratified numbers). **The `RATE` row is not met by this record**:
the row also needs `f_s,max` from `RAW-TAP` to exceed 8.0 MHz for the floor
and to cover 40 MHz for the stretch. The record's `reading` carries these
statements, and `flow/README.md` repeats them beside the synthesis record.

Records are append-only: `--record [DIR]` writes
`DIR/<UTC stamp>-<netlist hash prefix>.json` (default DIR
`records/throughput`) and refuses to overwrite, and refuses `records/`
itself, where `tests/test_gate_level.py` would read the newest file as a
gate-level record. `tests/test_throughput.py` checks the newest throughput
record against the committed tree with no tools: it is a passed run of the
committed netlist's hash, names both cell-model hashes and the tool
versions, was made with the committed bench, models and runner, counts
7813 words in 7813 blocks of at least 10⁶ periods at both clock periods
with rates that recompute from the window, saw `data_ready` high on every
fed cycle with nothing latched, caught the control, and says what it is
not; both READMEs cite it by name.

**Superseded record.** `records/throughput/20261222-101440-6b840763.json`,
the first run of 2026-12-22, is superseded by
`records/throughput/20261222-112809-6b840763.json`, the re-run the result
above cites. The older file stays in the tree unedited, as the append-only
rule requires (`spec/target-spec.md`, "Evidence rules"), and still reads
`status: pass`. It was made before commit `f9a5843`, which made the runner
check the transfer logs for completeness, and it is superseded for three
reasons:

- **The control's first missing transfer.** Its
  `negative_control.first_cycle` reads `505237`. That is the reading of the
  comparison as it then was, which stamped a missing word with the cycle of
  the next transfer the log did hold. The corrected comparison reports the
  cycle on which the model expected the word, and the newer record reads
  `501300`.
- **No handshake count.** It has no `accepted_handshakes` at either clock
  period or on the control, and no `transfers` length on the control: the
  bench did not yet count accepted handshakes, so none of its three
  transfer logs was checked against an independent count.
- **Bench sources.** Its `bench.sources` hashes of
  `throughput/trng_throughput_bench.v`, `throughput/test_throughput.py` and
  `throughput.py` are those of the bench, the cocotb case and the runner
  before that commit, not of the committed files.

What is unchanged is the count. Both records are passed runs of the same
netlist hash, cell-model hashes, stream, parameters and window, and both
count 7813 accepted words in the window at both clock periods: 2.0 Mbit/s
at 125 ns and 10.0 Mbit/s at 25 ns. Both controls were caught with 30 of
the 7813 window words missing. The two runs are not otherwise identical:
the older one resolved the PDK with `klt pdk find` and the newer one
through `SG13G2_PDK_PATH`, so the newer record has no `pdk.install_sha256`
or `pdk.reported_version`, and the two name different `klt` versions
(`tools.klt`).

## Test entry points

From the repository root:

```
python3 -m unittest discover -s verification/tests -t verification/tests   # PDK-free, simulator-free
python3 verification/smoke.py                                              # cocotb + Icarus; no PDK
python3 verification/smoke.py --require-tools --json
python3 verification/gate_level.py                                         # cocotb + Icarus + the PDK; the netlist at gate level
python3 verification/gate_level.py --record verification/records           # the same, appending a record
python3 verification/throughput.py                                         # cocotb + Icarus + the PDK; the RATE row's count at 8 MHz and 40 MHz
python3 verification/throughput.py --record                                # the same, appending a record under verification/records/throughput
python3 verification/functional_verification.py                           # the digital bench through the pinned klt, with its planted-fault control
python3 verification/functional_verification.py --write-report            # the same, writing a passing run's envelope to flow/functional-verification-report.json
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

The gate-level runner skips the same way, with a reason naming the missing
tool or the three ways to name the PDK install, and `--require-tools` turns
that into a failure. A netlist, RTL or PDK that is not what the record
binds refuses the run with exit 3 before any simulator starts. One test in
`tests/test_gate_level.py` runs the real gate-level bench and skips when
cocotb, Icarus or the PDK is absent; the rest need none of them.

The throughput runner shares that discipline: the same skips, refusals and
`--require-tools`, and a record directory of its own. One test in
`tests/test_throughput.py` runs the real throughput bench, the control
included, over a short window and skips likewise; the rest need no tool.

The `klt functional-verification` runner needs `uvx` on `PATH`, Icarus
Verilog and the network to install the pinned build once. It has no skip,
because it is not a smoke check but the producer of a cited record, and it
fails with exit 1 naming what `klt` reported when the bench fails, a case is
missing, skipped or listed twice, a report's counts are not the tally of
its per-test statuses, or the planted fault is not caught at its own
assertion by a case listed as failed. Its unit tests need none of those
tools.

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
planted-fault negative control, the digital partition rows both digital
benches' thirteen cases and both controls, and the gate-level rows the
eleven cases the netlist's parameter set can exercise of the same bench and
both planted netlist faults. The CI row is evidence from the `CI`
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
| local (gate-level run of the netlist, issue #42) | 1.9.2 | 13.0 (stable) | 3.12 | 2026-12-20 | `gate_level_bench` 11/11 applicable cases passed, 2 recorded inapplicable; `digital` `TESTS=13 PASS=13` and `digital_small` `TESTS=13 PASS=13` unchanged; both planted netlist faults caught, each at its own named assertion (`records/20261220-221732-6b840763.json`) |
| local (gate-level run of the netlist, issue #42) | 2.0.1 | 13.0 (stable) | 3.12 | 2026-12-20 | same result on all 11 cases and both planted netlist faults |
| local, through the `klt` pinned in `layout/toolchain.json` (`klt functional-verification`, `flow/README.md`) | 2.1.0 (the pin's extra) | 13.0 (stable) | 3.11 (the pin's environment) | 2026-12-22 | `digital` `TESTS=13 PASS=13 FAIL=0 SKIP=0`; the `retrip_off_by_one` control caught at its own named assertion (`flow/functional-verification-report.json`) |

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

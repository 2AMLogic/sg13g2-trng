# flow

Synthesis, static timing analysis, functional verification and
place-and-route recipes (Yosys, OpenROAD, Icarus Verilog and cocotb), driven
through klt. The committed `klt` reports here are cited in
[`signoff/block-manifest.json`](../signoff/block-manifest.json)
([`signoff/README.md`](../signoff/README.md)).

## Toolchain and PDK

Every command below runs from the repository root with the `klt` commit
pinned in `layout/toolchain.json` — `7e828bd942921e45841a7eec6bd02011212700d8`
when this record was made — taken through `uvx` from the pin itself rather
than whatever `klt` is on `PATH`. That is the same invocation
`sim/harness/signoff_check.py` uses for the grader, and it is why both
committed reports record `provenance.klt_git_commit` equal to the pin. The
digital library is the IHP-Open-PDK `ihp-sg13g2` variant (release `0.3.0`,
the install `sim/toolchain.json` pins); its 1.2 V-class `sg13g2_stdcell`
Liberty corners live under `libs.ref/sg13g2_stdcell/lib/`.

```sh
KLT_INSTALL=$(python3 -c 'import json; print(json.load(open("layout/toolchain.json"))["klt_install"])')
klt() { uvx --from "$KLT_INSTALL" klt "$@"; }
# `openroad` on PATH is the container wrapper (openroad/orfs, OpenROAD
# 26Q3-1510-g6cb3f2b704); it bind-mounts $PDK_ROOT, so name the install.
export PDK_ROOT=$(klt pdk find --pdk ihp-sg13g2 --format json | jq -r .root)
```

`PDK_ROOT` is exported for both steps so the wrapper mounts the Liberty
files and both records name the same PDK resolution
(`provenance.pdk.source: "PDK_ROOT environment variable"`).

## Digital synthesis: `klt synthesize` (issue #36)

`synthesize-request.json` maps the committed digital partition —
`trng_digital`, over `trng_conditioner` — from the three RTL files of
`rtl/` onto `sg13g2_stdcell` at the typical corner, with ABC given the
RATE row's baseline clock as its delay target (`clock_period_ns: 125.0`).
All three RTL files are declared as `sources`, `trng_health_test.v`
included although `trng_digital` does not instantiate it, so
`provenance.input.content_hash` binds every RTL file of the partition: an
edit to any of them drifts the record. The design is elaborated at the
in-file parameter defaults (`parameters: {}`, `defines: {}` in the report):
`N = 3`, `W = 1024`, `C_RCT = 87`, `C_APT = 828`, `C_LIVE = 1076` per ring,
`K = 4` — the design-point bench values of `rtl/README.md`, not ratified
numbers; `N` and `C_LIVE` wait on analog characterization, and the area
moves with `N`.

```sh
rm -rf flow/build/synth        # outputs.dir is claimed exclusively
klt synthesize flow/synthesize-request.json --format json > flow/synthesize-report.json
cp flow/build/synth/trng_digital_synth.v flow/trng_digital_synth.v
```

`outputs.dir` lands the run in the git-ignored `flow/build/synth/`; the
committed netlist is the copy at `flow/trng_digital_synth.v`, bound to the
report by `netlist_sha256`. **Recorded result** (`synthesize-report.json`,
2026-12-20; klt `0.10.6.dev12+g7e828bd94292`, Yosys `0.67+post`
`b8e7da6f`, deck `sg13g2_stdcell__typ_1p20V_25C`, Liberty sha256
`7677a891…`):

| Reading | Value |
|---|---|
| `status` / exit | `ok` / 0 |
| `instance_count` / `area_um2` | 940 / 17,387.09 µm² (`sequential_area_um2` 10,483.60 µm²) |
| cell types | 25, all `sg13g2_*`; 214 `sg13g2_dfrbpq_1` registers, the rest combinational |
| `structural` | `latches` 0, `comb_loops` 0, `multi_driven` 0, `has_critical: false` |
| `blackbox_modules` | `[]` (`memory_mapping.status: none_detected`) |
| `warnings` | 2, both `other`: Yosys's `Replacing memory \live_ref with list of registers` (the N-bit `live_ref` array becomes N registers); **0 latch warnings** |
| `cell_exclusions` | IHP's five LibreLane-excluded cells (`lgcp_1`, `sighold`, `slgcp_1`, `sdfbbp_1`, `dfrbp_2`) absent from the netlist |
| `timing` (ABC `stime`, region-local, **not STA**) | 2002.33 ps against the 125,000 ps target |
| `leakage_power_nw` | 194.0 nW (`cell_leakage_power` roll-up at this corner; not a `PWR` reading) |
| `provenance.input.content_hash` | `sha256:30b2386f…` (the three RTL files) |
| `netlist_sha256` | `6b84076386dc8b57be0a90a780b916c3c71d4605ebe20d67507f7fbc15a714fc` |

`sta` is `null` in the report: the `klt_statime_native` extension is not
shipped with the installed package, which is what `klt sta` below is for.

**Freshness.** With no Yosys and no PDK, the cheap check re-hashes the RTL
sources and committed netlist and compares the effective parameters, defines
and ABC mapping settings against the record (exit 0 `match`, 3 `drifted`):

```sh
klt synthesize flow/synthesize-request.json \
    --check flow/synthesize-report.json --skip-deck --netlist flow/trng_digital_synth.v
```

`--skip-deck` omits the Liberty hash (listed in `skipped[]`); drop it on a
PDK host to pin the deck too, and add `--rerun` to re-synthesize and diff
every verdict-bearing field. CI runs the pure-Python equivalent of these
checks on a cold checkout in `verification/tests/test_flow_evidence.py`.

**Gate-level simulation.** The mapped netlist is checked against the
normative behavioural model (`verification/digital_model.py`) by the digital
partition's own cocotb bench run at gate level:
`python3 verification/gate_level.py --record verification/records`
(`verification/README.md`, "Gate-level run"). The bench top is compiled with
`flow/trng_digital_synth.v` and the `sg13g2_stdcell` Verilog cell models of
the pinned IHP-Open-PDK 0.3.0 install — the path resolved as the Liberty
decks above are — instead of the RTL, and only after the netlist's SHA-256
is checked against this record's `netlist_sha256`. **Recorded result**
(`verification/records/20261228-204829-6b840763.json`, 2026-12-28; netlist
sha256 `6b840763…`, cell models `sg13g2_stdcell.v` `9c91c531…` and
`sg13g2_udp.v` `5491a3ed…`, Icarus Verilog 13.0, cocotb 1.9.2, zero delay):

| Reading | Value |
|---|---|
| parameter set | the in-file defaults this netlist was synthesized at: `N = 3`, `W = 1024`, `C_RCT = 87`, `C_APT = 828`, `C_LIVE = 1076` on every ring, `K = 4`, so `L = 1076` |
| cases | 11 of the bench's 13 pass, 19,969,500 ns of simulated time in all; the other 2 need a ring with `C_LIVE < L` and are recorded as not applicable, not run |
| reset | all 214 `sg13g2_dfrbpq_1` instances reset on `rst_n`; the bench's own reset defines every state bit |
| compiler | 68 Icarus notices, all `ifnone with an edge-sensitive path is not supported` from the cell models' `specify` blocks, which a zero-delay run does not time; no other diagnostic |
| planted netlist faults | the trip input of the restart OR stuck at 0 fails `trip_edge_data_valid`; the set input of the `fault` latch stuck at 1 fails `retrip_last_sample` |

**Not shown by this record.** Timing-annotated (SDF) simulation (which is run
on the routed netlist, under "Delay-annotated simulation" below), and — at this netlist —
the two bench cases that need a shorter liveness cutoff
(`test_block_fault_acceptance_trace` and `test_raw_tap_is_never_gated`,
which the RTL bench runs with its `C_LIVE = (1076, 639, 87)` override).
The gate-level run is the *functional* simulation the `RATE` row's test
condition names, at the in-file defaults; the row's own count of accepted
words over ≥ 10⁶ sample periods with `data_ready` high, at 8 MHz and
40 MHz, is the next record.

Formal equivalence is a separate record, below ("Equivalence to the RTL").

**Sustained throughput: the `RATE` row's count (issue #47).**
`python3 verification/throughput.py --record` compiles a second bench top
(`verification/throughput/trng_throughput_bench.v`) with this same netlist
and the same cell models, after the same binding checks and refusals, and
feeds the netlist a healthy pseudorandom stream with `data_ready` high on
every sample period — once at a 125 ns clock (8.0 MHz, the row's baseline
`f_s`) and once at 25 ns (40 MHz, its stretch). The counting window is the
1,000,064 sample periods after the first accepted word (7813 blocks of 128
samples, the smallest whole number of blocks that is at least 10⁶); the
start-up interval through that first word is read apart from it.
`verification/README.md`, "Sustained throughput on the netlist", has the
bench, the window and the negative control. **Recorded result**
(`verification/records/throughput/20261222-112809-6b840763.json`,
2026-12-22; netlist sha256 `6b840763…`, the same two cell models; Icarus
Verilog 13.0, cocotb 1.9.2, Python 3.12.3, zero delay):

| Clock | Window | Accepted words | words/s | Rate | Start-up interval |
|---|---|---|---|---|---|
| 125 ns (8.0 MHz) | 7813 blocks = 1,000,064 sample periods (0.125008 s) | 7813 | 62,500 | 2.0 Mbit/s — the target floor, exactly | 1205 sample periods, 150.6 µs |
| 25 ns (40 MHz) | the same cycles (0.0250016 s) | 7813 | 312,500 | 10.0 Mbit/s — the stretch, exactly | 1205 sample periods, 30.1 µs |

Over each run all 7814 transfers (the first word and the window's 7813)
equal the normative model's cycle for cycle, the stream is fed from a reset
release (seed 47047, 1,001,269 samples), the run ends with `fault` low and
`trip_count` 0, and the netlist saw `data_ready` high on every one of its
1,001,269 fed cycles. The negative control — the same build with the
consumer withdrawing `data_ready` for 4000 fed cycles (about 31 blocks, so
the two-word FIFO and the gathering block fill and the conditioner admits
nothing more) from cycle 501,237. The first missing transfer is at cycle
501,300, and 30 of the model's 7813 window words are missing. The log
matches the bench's independent count of 7784 accepted handshakes.

**What this count is.** A zero-delay functional count at `N = 3`: the
cell models' `specify` blocks are compiled and not timed, and no SDF is
annotated, so the 25 ns run shows nothing about timing at 40 MHz (the
netlist has been timed only at 8 MHz, above) — the rate is the digital
partition's conditioning cadence of one 32-bit word per 128 samples,
multiplied by the sample clock, on a healthy pseudorandom stream and not on
a simulation of the entropy source. **The `RATE` row is not met by this
record**: the row also needs `f_s,max` from `RAW-TAP` to exceed 8.0 MHz for
the floor and to cover 40 MHz for the stretch, and the parameter set is the
in-file defaults (bench values, not ratified numbers).

## Equivalence to the RTL: `klt equiv` (issue #81)

`equiv-request.json` compares `trng_digital`, elaborated from the three RTL
files at the in-file defaults, with `trng_digital_synth.v`, whose cells take
their logic from the typical-corner Liberty of the synthesis record. It sets
`"engine": "yosys-sequential"` (the default `yosys` engine is combinational
only) with `induction_depth: 4`. One command, from the repository root (PDK
`ihp-sg13g2` 0.3.0; `yosys` and `iverilog` on `PATH`; under a minute):

```sh
python3 verification/equivalence.py --write-record
```

It takes `klt` from the pin, refuses a netlist the synthesis record does not
name, runs the request and both negative controls, and writes
`equiv-report.json` (`klt`'s envelope as returned) and `equiv-record.json`.
The envelope has one combined source hash and no list of what was compared,
so the record adds each input file's SHA-256, the tool versions and the name
of every compared bit, read from the Yosys log in the git-ignored
`flow/.klt/`.

**Verdict: equivalent** (2026-12-25; klt `0.10.6.dev12+g7e828bd94292`, Yosys
`0.67+post` `b8e7da6f`, Liberty sha256 `7677a891…`, netlist sha256
`6b840763…`; exit 0):

| Reading | Value |
|---|---|
| `$equiv` cells | 308 proven, 0 unproven |
| outputs | all 55 output bits of the top are among the compared bits |
| registers | the Q nets of all 214 flip-flops are among the compared bits |
| unproven | none |

**Negative controls.** Neither planted netlist is reported equivalent. Both
are `inconclusive` (exit 4), not `counterexample`: the bounded search found a
trace which the `iverilog` replay did not reproduce
(`counterexample_not_reproduced`), so no divergence is demonstrated.

| Planted netlist fault | Left unproven |
|---|---|
| `sg13g2_nor2_1 _322_` becomes `sg13g2_nand2_1` | the 32 `data` bits and `data_valid` |
| the set input of the `fault` latch (`sg13g2_o21ai_1 _736_`, pin B1) tied to 1 | `fault` |

**What the proof covers.** It is an inductive proof on a two-valued,
zero-delay model: if the paired bits agree over 4 cycles, they agree on the
next, for every input, `rst_n` included. It does not cover unknown (`x`)
power-up values, timing, or the routed netlist of `par/`. It holds at the
in-file defaults only (`N = 3`, `K = 4`).

**Freshness.** `verification/tests/test_equivalence_evidence.py` fails, with
no tools, when any RTL file, the netlist, the request or the report no longer
matches the record. `klt equiv flow/equiv-request.json --check
flow/equiv-report.json` (with `PDK_ROOT` set) checks the same report with
`klt`. Re-run the command above after any change to an input.

## Multi-corner STA: `klt sta` (issue #36)

`sta-request.json` times the committed `flow/trng_digital_synth.v` — the
exact bytes the synthesis record pins — in one Verilog-mode request at the
three paired `sg13g2_stdcell` corners of `spec/target-spec.md` ("Digital
rows"), so every corner analyses the same netlist. `klt sta` takes no
`_comment`, so the request's choices are recorded here:

| Field | Value | Why |
|---|---|---|
| `pdk.corners` | `typ_1p20V_25C`, `slow_1p08V_125C`, `fast_1p32V_m40C` | exactly the three paired 1.2 V-class corners; the 1.5 V overdrive decks beside them are outside the operating box |
| `clock_port` / `clock_period_ns` | `clk` / 125.0 | the RATE row's baseline `f_s` = 8.0 MHz, at every corner (the corners are Liberty corners, not frequency corners) |
| `wire_load_model` / `wire_load_mode` | `5k` / `top` | a from-scratch netlist has no wires to extract from, and the pinned OpenROAD estimates zero wire capacitance when no model is set; the library's own `wire_load_selection("4_metls_routing")` maps the mapped 17,387 µm² to `5k` (12,701–31,752 µm²), and `top` is its `default_wire_load_mode` |
| `input_transition_ns` / `input_transitions` | 0.75 ns on every input | the external boundary drives every input with a 10–90 % slew of at most 1 ns; this library measures slew at 20–80 % (`slew_lower/upper_threshold_pct` 20/80), so that boundary is 1 ns × 60/80 here |
| `output_load_pf` / `output_loads` | 0.05 pF on every output | the same boundary loads every output with 50 fF |
| `driving_cell`, `driving_cells`, `clock_driving_cell` | absent | the request specifies input slew directly and names no external driver |
| `input_delay_ns`, `output_delay_ns`, `input_delays`, `output_delays` | absent | the boundary fixes slew and load but states no arrival-time budget, and the sampler clock-to-Q that launches the N + 1 crossings is uncharacterized (`ENT-SRC`, `GATE`). Inventing one (0 ns) times the `enable → raw_valid` feed-through at exactly 0 ns hold slack and hides the netlist's own worst register-to-register hold path |
| `clock_transition_ns` | absent | the ideal clock uses the engine's default slew |
| `clock_uncertainty_ns` | absent | the reported setup and hold slack include no clock uncertainty margin |
| `timing_derate` | absent | the analysis uses each Liberty corner's delays without an early or late derate |
| `false_path_from`, `multicycle_paths` | absent | the request excludes no input paths and gives no register path extra clock cycles |
| `generated_clocks`, `clock_groups` | absent | `clk` is the only timing clock, so there are no derived clocks or asynchronous clock groups |
| `power_activity`, `power_activity_pins` | absent | the power estimate uses OpenSTA's default switching activity with no global or per-pin override |

```sh
klt sta flow/sta-request.json --format json > flow/sta-report.json
```

**Recorded result** (`sta-report.json`, 2026-12-20; klt
`0.10.6.dev12+g7e828bd94292`, OpenROAD `26Q3-1510-g6cb3f2b704`; PDK
`ihp-sg13g2` `fetched:0.3.0`). This is a **pre-layout netlist estimate**
(`geometry_source: netlist_estimate`, `clock_mode: ideal`): wire-load-model
parasitics, no placement, no clock tree, no SPEF. It is not a post-route
number.

| Corner | Liberty deck (sha256) | Setup slack WNS / TNS (ns) | Hold slack WNS / TNS (ns) | `fmax_mhz` | Setup / hold viol. |
|---|---|---|---|---|---|
| `typ_1p20V_25C` | `sg13g2_stdcell_typ_1p20V_25C` (`7677a891…`) | 118.974 / 0 | 0.19726 / 0 | 165.953 | 0 / 0 |
| `slow_1p08V_125C` | `sg13g2_stdcell_slow_1p08V_125C` (`1ac6a030…`) | 115.370 / 0 | 0.31241 / 0 | 103.843 | 0 / 0 |
| `fast_1p32V_m40C` | `sg13g2_stdcell_fast_1p32V_m40C` (`f191a313…`) | 121.070 / 0 | 0.13203 / 0 | 254.478 | 0 / 0 |

Every corner reports `timing_status: "constrained"` (real measurements, not
OpenSTA's `1e+39` sentinel), `liberty_warnings.count: 0`, 0 unclocked
registers, and 0 `max_transition` / `max_capacitance` violations under the
stated loads. The worst setup path launches at the synchronized raw sample
(`raw_s/Q`, the second synchronizer stage) and ends in the conditioner's
queued-word register (`u_conditioner/_699_/D` at typ and slow,
`_721_/D` at fast); the worst hold path at every corner is the raw
synchronizer's own second stage, `raw_m/Q → raw_s/D`, a register-to-register
wire with no logic between them. `fmax_mhz` is OpenROAD's estimate from
same-edge setup paths and excludes rise-to-fall and fall-to-rise paths, so
it can overstate the achievable clock. `estimated_power_mw` (0.098 / 0.080 /
0.118) is OpenSTA's default-activity figure over estimate-only parasitics
and is not a `PWR` reading.

`constraint_completeness` reports `incomplete` by construction: the 59
unconstrained endpoints are the 55 output-port bits and the four
first-stage synchronizer register inputs the crossings drive directly
(`raw_m`, `ring_m[2:0]`), left untimed because no arrival budget exists for
them (above). The slacks in the table are therefore the partition's
register-to-register paths. `rst_n` recovery/removal is likewise untimed.

**Freshness.** The cheap check re-hashes the netlist and each corner's
Liberty against the record with no OpenROAD run (exit 0 `match`, 3
`drifted`); it needs the PDK for the three decks:

```sh
klt sta flow/sta-request.json --check flow/sta-report.json
```

Add `--rerun` to re-time and diff; tool versions and the run-scoped
`engine_log` are excluded from that diff. The Python evidence check also
compares the report's `clock_transition`, `clock_uncertainty` and
`timing_derate` blocks with the request and checks that the path exceptions,
additional clock declarations and activity overrides listed above are absent.

**What this evidence is.** Digital evidence for T1 items 1 and 5 toward the
tracker in #4: the partition maps cleanly to `sg13g2_stdcell`, and its one
mapped netlist links and closes at the three paired corners at 8 MHz with
at least 115 ns of register-to-register setup slack and 0.132 ns of hold
slack. It claims no row: `RATE` has its zero-delay gate-level count (above)
and still needs `f_s,max` from `RAW-TAP`, `IF` the boundary arrival times,
and `TTFV` the ring start-up. Performance ratification and full T1 closure
stay in #4. Both records back the digital partition's citations: the
synthesis report through the item 1 attestation's freshness command, the
STA report as the timing half of item 5
([`signoff/README.md`](../signoff/README.md)).

## Functional verification: `klt functional-verification`

`functional-verification-request.json` runs the digital partition's own
cocotb bench through the pinned `klt`, so the run's per-test verdicts come
back as a `klt` JSON envelope: the bit-exact functional regression half of
item 5's Digital column, which `klt signoff --manifest` cites beside the STA
report. The bench is the smoke runner's `digital` bench, unmodified
([`verification/README.md`](../verification/README.md), "The digital
partition bench"): `verification/digital/trng_digital_bench.v` over
`rtl/trng_digital.v` and `rtl/trng_conditioner.v`, driven by
`test_digital.py` against the normative model, at the smoke bench's
`digital` parameter set, whose per-ring liveness cutoffs
`C_LIVE = (1076, 639, 87)` let all 13 cases be driven.

The request cannot be re-run on its own from a fresh checkout. The bench
reads its long random stream from a vector file and appends to a detection
record, both named relative to the simulator's working directory, which is
the request's artifact directory `flow/.klt/functional-verification/`
(git-ignored), and only a runner writes them.
`verification/functional_verification.py` does what the smoke runner does
for the same bench and then hands the build and the run to the pinned build,
with cocotb from the pin's own `functional-verification` extra, never the
`klt` on `PATH`:

```sh
python3 verification/functional_verification.py --write-report
```

It writes `samples.hex` (the bench's 101,163-word stream from
`digital_model.bench_stream`) into the artifact directory, removes the stale
transfer log and detection record, runs the request from the repository
root and requires every case of the bench to pass. It then runs the
negative control: the same request with `--base-dir` on a scratch tree under
`verification/_build/` whose `rtl/trng_digital.v` carries the smoke bench's
`retrip_off_by_one` fault. Both verdicts are read from the per-test
statuses: each of the 13 cases must be listed exactly once, each count must
be the tally of the statuses listed, and the control's guarded case must be
`failed` (a skip is not a detection) with the other 12 `passed`.
`--write-report` writes a passing run's envelope to
`flow/functional-verification-report.json` and writes nothing on a failed
run. The request carries no `_comment`: its bytes are part of its own record
(`provenance.request_sha256`), so a comment edit would be drift. Its choices
are recorded here:

| Field | Value | Why |
|---|---|---|
| `sources` | the bench top, `../rtl/trng_digital.v`, `../rtl/trng_conditioner.v` | what `smoke.py` compiles for the `digital` bench; `trng_health_test.v` is not instantiated by `trng_digital`. `provenance.input.content_hash` digests these three files, so it differs from the synthesis report's hash over the three RTL files, and the manifest pins each envelope to its own |
| `hdl_toplevel` / `testbench` | `trng_digital_bench` / `test_digital`, found in `../verification/digital` | the smoke bench's top and module, through `search_path` |
| `parameters` | `N = 3`, `W = 1024`, `C_RCT = 87`, `C_APT = 828`, `C_LIVE = (1076, 639, 87)` packed as 373704033332, `K = 4`, `SAMPLE_WORDS = 101163` | the smoke bench's `digital` overrides, with the vector memory sized to the vector file; the packed `C_LIVE` is passed in decimal, as Icarus takes a parameter override |
| `testbench.plusargs` | `+samples=samples.hex`, `+count=101163`, `+transfers=transfers.txt` | basenames, because the simulator runs in the artifact directory where the runner writes the vector file |
| `env` | `TRNG_DIGITAL_COUNT`, `TRNG_DIGITAL_TRANSFERS`, `TRNG_DIGITAL_DETECT`, `TRNG_DIGITAL_C_LIVE = 1076,639,87` | what `test_digital.py` reads for the long-stream case and its per-ring cutoffs; no absolute path, so the record re-runs from any checkout |
| `options.random_seed` | 29 | pinned, so a re-run replays the same cocotb-level randomness (every stimulus stream is seeded separately by `digital_model.uniform_samples`) |
| `options.timescale` | `1ns`, `1ps` | the smoke runner's `TIMESCALE` |
| `options.coverage`, `options.sdf`, `options.initial_state` | absent | coverage needs Verilator, and this is a zero-delay RTL run: no SDF and no gate-level power-up state |

**Recorded result** (`flow/functional-verification-report.json`,
2026-12-22; klt `0.10.6.dev12+g7e828bd94292`, Icarus Verilog 13.0, cocotb
2.1.0 from the pin's extra on CPython 3.11 in the pin's own environment;
`provenance.input.content_hash` `sha256:966646f2…`,
`provenance.request_sha256` `38c3bc7a…`):

| Reading | Value |
|---|---|
| `status` / exit | `pass` / 0 |
| counts | 13 tests, 13 passed, 0 failed, 0 skipped |
| cases | the bench's 13, from `test_block_fault_acceptance_trace` to `test_long_random_stream_matches_the_model`, each with its `sim_time_ns` recorded (1,011,730 ns for the long stream) |
| `environment` | `icarus` 13.0, cocotb 2.1.0, seed 29; the parameters, plusargs and `env` of the request |
| planted-fault control | the same request on the `retrip_off_by_one` DUT: exit 3, 12 of 13 passed, exactly `test_retrip_on_the_last_rerun_sample_latches_fault` failed at `retrip_last_sample` |

**Freshness.** With no simulator and no cocotb, `--check` re-hashes the
request and each source and compares them with the record (exit 0 `match`,
3 `drifted`):

```sh
klt functional-verification flow/functional-verification-request.json \
    --check flow/functional-verification-report.json
```

An edit to the bench top, the RTL, the conditioner or the request is
`drifted`, naming `environment.sources[i].sha256`,
`provenance.input.content_hash` or `provenance.request_sha256`. CI runs the
pure-Python equivalent on a cold checkout in
`verification/tests/test_signoff_evidence.py`.

**What this evidence is.** The bit-exact functional regression of the RTL
at the smoke bench's parameter set, as item 5's Digital column names it,
toward the tracker in #4. It runs on the RTL, not on
`flow/trng_digital_synth.v`: the netlist's own functional run is the
gate-level record above. Its liveness cutoffs, `C_LIVE = (1076, 639, 87)`,
are also not the `C_LIVE = 1076` on every ring that the netlist was
synthesized and timed at, so this report and the STA report cited beside it
for item 5 are evidence for two configurations, not one. No SDF is
annotated, so it is not post-layout evidence (that is item 7, below). The verdict is provisional
while the performance rows remain `PROPOSED`, and the report must be
regenerated when `N` is chosen, because its parameter set is the bench's,
not a ratified one
([`signoff/README.md`](../signoff/README.md)).

## Place-and-route of the digital partition (issue #80)

One command, from the repository root, repeats the routed result from the
committed netlist and requests (PDK `ihp-sg13g2` 0.3.0 and an `openroad` on
`PATH`; about 10 minutes, two single-threaded local routes):

```sh
python3 flow/par/run.py
```

It takes `klt` from the pin through `uvx`, routes `trng_digital_synth.v`
(`par/request-par.json`: `power` preset `sg13g2`, 125 ns clock, repair corner
slow, 40 % utilization target, seed 1), times the routed DEF with its SPEF at
the three corners, extracts, runs LVS, ERC and DRC, runs the two tool-side
negative controls and writes `par/record.json`, which binds every input,
artifact and report by SHA-256. The parameters are the in-file defaults:
**`N = 3`, `K = 4`**. After a ring-count change, re-run synthesis (above),
then this command, then re-mint the item 2 attestation and move the
manifest's layout pins ([`signoff/README.md`](../signoff/README.md)).
`python3 flow/par/check_record.py` judges the committed
record with no tools; CI runs it through
`verification/tests/test_par_evidence.py`.

The routed DEF, GDS, as-built netlist, SPEF (the extracted parasitics) and
LVS layout netlist are in `par/route/`. The GDS, attested as
`../signoff/item2-digital-attestation.json`, and the DRC, LVS, ERC and
place-and-route reports are cited in
[`signoff/block-manifest.json`](../signoff/block-manifest.json) for T1 items
2, 3, 4 and 11 of the digital partition ([`signoff/README.md`](../signoff/README.md)).

**Recorded result** (2026-12-25; klt `0.10.6.dev12+g7e828bd94292`, OpenROAD
`26Q3-1510-g6cb3f2b704`, KLayout 0.30.14). Two consecutive runs gave
byte-identical DEF, GDS, netlists and SPEF.

| Reading | Value |
|---|---|
| route | die 46,868 µm², core 42,424 µm², utilization 44.8 %, wirelength 30,909 µm, 987 logic and buffer instances (214 flip-flops); 0 routing DRC and 0 antenna violations |
| `power` block (`par/par.json`) | `pdn: true`, `tapless: true`, `tapcell_master: null`, VDD/VSS; placed PDN read back from the DEF as `complete` |
| LVS (`par/lvs.json`) | `status: match`, `power_connectivity.status: match`, reference the as-built netlist, 0 errors |
| ERC (`par/erc.json`) | 1 island each for VDD and VSS, 0 findings, `missing_tie` checked for both `nwell_vdd` and `psub_vss` |
| DRC (`par/drc.json`) | `klt drc --deck sg13g2`: 0 violations, 60 rules checked |

Post-route STA (`par/sta.json`; propagated clock, SPEF annotated on 997 of
997 nets, the same input slew and output load as the pre-layout run):

| Corner | Setup WNS (ns) | Hold WNS (ns) | Setup / hold violations | `fmax_mhz` |
|---|---|---|---|---|
| `typ_1p20V_25C` | 120.653 | 0.189 | 0 / 0 | 230.0 |
| `slow_1p08V_125C` | 118.150 | 0.297 | 0 / 0 | 146.0 |
| `fast_1p32V_m40C` | 122.127 | 0.126 | 0 / 0 | 348.0 |

**Negative controls.** The same request without `power`
(`par/control-nopower.json`) still returns `status: ok`, and the record
checker's power gate refuses it (`pdn: false`). An n-well tie declaration
that nothing can satisfy (`par/control-erc-notie.json`) raises
`erc.missing_tie`, so the clean tie read is not vacuous. A changed netlist or
layout fails the freshness test.

**Limits.**

- **Timing** in `par/sta.json` has no input or output arrival budget (59
  unconstrained endpoints, as before layout), so its slacks cover
  register-to-register paths only. The boundary is timed separately, under
  "Input and output timing" below. Neither has clock uncertainty or derate.
- **DRC** is klt's curated deck, not IHP's signoff deck. `par/drc.json`
  `coverage` lists 8 skipped rules (MIM, nActiv), the unchecked and
  unmodelled rules, and no density rules. It also carries one implant
  warning (gate-crossed Activ in NWell with no `pSD`/`nSD` drawn). The PDK's
  own main and maximal decks are run separately, below.
- **LVS** compares the layout with the router's as-built netlist. It does
  not show that netlist equivalent to the synthesis netlist, and device
  bodies are not verified (cells are abstracted). The as-built netlist is
  simulated with its delays below; that is a functional run of the bench,
  not an equivalence proof.
- **ERC** `psub_vss` rests on the spec's `common_native_substrate`
  assertion (`par/erc-spec.json`, taken from `sg13g2-usb2-phy`).
- `par/extract.json` warns of Metal1 clusters joining no extracted net; the
  cells are abstracted here and each cluster fits within one cell row
  (3.8 µm), but they have not been traced one by one.
- This is evidence for the digital partition. It backs the digital rows 2,
  3, 4 and 11 of the signoff manifest, each on its own terms and within the
  limits above ([`signoff/README.md`](../signoff/README.md)), and it
  changes no spec row's status.

## PDK-native DRC of the routed block (issue #131)

```sh
python3 flow/par/drc_native.py --pdk-dir <IHP-Open-PDK>/ihp-sg13g2   # ~3 min
python3 flow/par/drc_native.py --check                               # no tools; CI
```

This runs IHP's own `ihp-sg13g2.drc` (tables `main`) and
`rule_decks/sg13g2_maximal.drc` through `klt drc --engine klayout` on top cell
`trng_digital` of the committed `par/route/trng_digital.gds`, then each deck on
a planted-violation fixture and its twin. It needs `uvx`, the KLayout
application 0.30.12 and IHP-Open-PDK v0.3.0 (commit
`5cccb161f7492697cfa52eb14dc03beb00bdca9e`):

```sh
git clone --depth 1 --branch v0.3.0 --filter=blob:none --sparse \
    https://github.com/IHP-GmbH/IHP-Open-PDK.git
git -C IHP-Open-PDK sparse-checkout set ihp-sg13g2/libs.tech/klayout
```

The runner invokes `uvx --from <klt_install> klt` for both drawing and DRC.
The install URL in `layout/toolchain.json` selects commit
`7e828bd942921e45841a7eec6bd02011212700d8`. Use `--klt /path/to/klt` to
supply an explicit executable. Use `--out DIR` to write to a different
directory and `--check --out DIR` to validate those results against the
repository pin and routed GDS.

The command refuses a PDK whose deck files, includes or rule data differ from
`par/drc-native/pin.json`. Both decks and their controls run from a read-only
copy of the pinned files, verified after copying, so the recorded hashes are
those of the files KLayout read. The pin, the provenance checks and the fault/twin
design come from
[`sg13g2-io-ring`](https://github.com/2AMLogic/sg13g2-io-ring/blob/9bae00d4c35913a830b4d331e20c3a365b30772c/layout/run_native_drc.py).
Adapted for this block: two decks only; rules are classified from each deck's
own log and report categories; markers are attributed by cell; the fixtures use
the top-cell name `trng_digital`.

**Records.** `par/drc-native/main.json` and `maximal.json` hold the input hash,
PDK release and commit, hashes of every file the deck loads, KLayout and klt
versions, switches, per-rule status and marker counts, each marker (rule, cell,
cell-local bounding box, shapes, attribution) and the control. Both decks use
the same GDS snapshot. If the source GDS changes before publication, both
records fail. The maximal deck also reports counts in its log. The runner
sums repeated entries and checks those counts against the report database for
the block and each control fixture. A failed or partial run has
`completed: false` and lists `problems`. `klt` reports these runs as
`coverage_unknown`.

**Result** (2026-12-29, KLayout 0.30.12, klt `0.10.6.dev12+g7e828bd94292`).

| Deck | Markers | Evaluated, zero markers | Inapplicable | With markers | No execution evidence |
|---|---|---|---|---|---|
| main | 0 | 195 | 395 | 0 | 2 |
| maximal | 0 | 168 | 104 | 0 | 0 |

There are no findings to fix, reroute or report against the library. The
attribution of each deck's 0 markers is 0 standard-cell library, 0 router/PDN,
0 fill (none is inserted) and 0 unresolved.

**Controls**, same switches as the block run:

| Deck | Planted fault | Expected location (um) | Fault | Twin |
|---|---|---|---|---|
| main | Metal1 gap of 0.10 um (`M1.b`) | 1.0, 0.0 to 1.1, 1.0 | marker there | none |
| maximal | p+ Activ in an NWell with no tie (`LU.a`) | 15, 5 to 25, 15 | marker there | none |

**Coverage limits.**

- *Evaluated* means the deck logged the rule and opened its report category. A
  control exercises one rule per deck, not every rule.
- *Inapplicable* is the runner's inference: every layer that the rule needs
  in order to report a marker is empty in the block (fill, MIM, slits,
  SalBlock, LBE and others, listed per rule id in `drc_native.py`), so a zero
  there says nothing. Rules that read derived or other-datatype geometry
  (pads, seal ring, resistors, bipolars, Schottky diodes, isolated NMOS) are
  not excluded. Many rules counted as zero-marker may therefore have had no
  geometry to read.
- *No execution evidence* (main deck): `Seal.l` is logged but opens no report
  category, and `padc.f` has a category but no log line. Neither counts as
  evaluated.
- Both decks generate nBuLay from NWell and combine it with drawn nBuLay.
  The routed GDS has 0 µm² drawn and 10,854.283225 µm² after derivation in
  each deck. The runner requires both source layers to be empty to exclude
  `NBL.*`. Main `NBL.b` through `NBL.f` and maximal `NBL.a` ran with zero markers.
- **Density was not evaluated.** Neither deck holds the density rules, the
  PDK's `density.drc` was not run, and no metal or Activ fill is inserted.
- **Antenna was not evaluated** by these decks or by `antenna.drc`. The
  router's zero antenna violations is a separate, tool-side reading.
- **Conclusions that need the composed chip:** density and fill (`*Fil.*` and
  the density minima and maxima); antenna over complete nets; seal ring
  (`Seal.*`), pads and passivation (`Pad.*`, `Pas.*`); metal slits (`Slt.*`)
  once wide metal and pads exist; latch-up (`LU.*`) with I/O, taps and
  neighbouring diffusion in place; spacing and enclosure across the block
  boundary; and chip-total rules such as `MIM.gR`.

This is supplemental evidence for the digital partition. The signoff manifest
still cites the curated-deck `par/drc.json`, with its qualification unchanged.

## Input and output timing of the routed block (issue #128)

```sh
python3 flow/par/io_timing.py           # ~10 min; publishes a validated par/io/ record
python3 flow/par/io_timing.py --check   # no tools; CI runs this
```

`klt sta` at the pin, on the unchanged `par/route/` DEF and SPEF, propagated
125 ns `clk`, the input slew and output load of `par/sta.json`. The RTL, the
layout and `par/sta.json` are not touched. Each run's request
(`par/io/request-<run>.json`, the applied constraints) and response
(`par/io/<run>.json`: per-port worst setup and hold paths, violating
endpoints, `constraint_completeness`, SPEF annotation, deck hashes) are
committed; `par/io/summary.json` binds them by SHA-256 and holds every number
below. Replay one run with
`klt sta flow/par/io/request-<run>.json --format json`. Regeneration stages
and validates the new record before replacing the committed record files.

SPEF annotation covers 997 of 997 design nets at every corner. The budget
report's `spef_annotation` also lists two partially annotated drivers. The
`enable` resistance network lacks connections to the boundary terminals
`enable` and `raw_valid`, which the DEF shows as distinct pins joined by
routed metal. The `raw_s` resistance network lacks the `raw_bit` terminal.
The 0 ns `enable → raw_valid` delay, the `enable`-launched paths (including
the latest register arrival and the `data_valid` feed-through), and the
`raw_bit` window are estimates from this model. The late register-launched
`data_valid` path from `_843_/Q` also uses `raw_s`.

**Coverage, all 65 port bits.**

| Class | Ports | Treatment |
|---|---|---|
| clock | `clk` | defines the timing reference |
| asynchronous | `rst_n` | `false_path_from`: it drives only flop `RESET_B` pins and has no specified relation to `clk`, so **recovery and removal are unchecked** |
| synchronous host inputs | `enable`, `clear_fault`, `test_req`, `data_ready` | min and max arrival |
| synchronous partition inputs | `raw_in`, `ring_in[2:0]` | min and max arrival. Each feeds a two-flop synchronizer, which tolerates a violation; they are timed because the sample taken on an edge is otherwise undefined |
| outputs (55) | `raw_bit`, `raw_valid`, `data[31:0]`, `data_valid`, `fault`, `fault_src[2:0]`, `trip_count[15:0]` | min and max delay budget |

The checker matches the port list to the netlist and verifies that every
report used a 125 ns clock at `clk`. It requires a setup and hold path for
each of the 63 timed bits in the budget and control reports. Both runs
report complete constraints, with zero unconstrained endpoints and zero
unclocked registers. The other runs deliberately constrain subsets of the
endpoints.

**Assumed budgets** (`spec/target-spec.md` states loads and slew but no
arrival time, so every number here is an assumption, fixed before the run):

| Budget | Value | Rationale |
|---|---|---|
| input min arrival | 1.0 ns | a same-edge launch takes at least this long to reach the pin |
| input max arrival | 75 ns | 60 % of the period: a falling-edge launch (62.5 ns) plus 12.5 ns |
| output external setup (`output_delays.max_ns`) | 37.5 ns | 30 % for the receiver; the block has until 87.5 ns, which leaves room for input-to-output paths |
| output earliest change (`min_ns`) | 0 ns | a same-edge receiver with no hold need and no skew |

**Results with the assumed budgets: no failing budget.**

| Corner | Internal only: setup / hold WNS (ns) | With I/O: setup / hold WNS (ns) | Setup / hold violations |
|---|---|---|---|
| `typ_1p20V_25C` | 120.653 / 0.189 | 11.125 / 0.189 | 0 / 0 |
| `slow_1p08V_125C` | 118.150 / 0.297 | 10.418 / 0.297 | 0 / 0 |
| `fast_1p32V_m40C` | 122.127 / 0.126 | 11.578 / 0.126 | 0 / 0 |

The with-I/O setup WNS is `enable → data_valid` at every corner; the hold WNS
is the same internal path as before.

**Limits, derived without the budgets.** The `probe-in` run applies arrival 0
to every synchronous input and leaves the outputs free, so each input's worst
path ends at a register. Slack moves one for one with arrival, so the latest
safe arrival is the setup slack and the earliest safe change is minus the
hold slack (negative: it may change that long *before* the edge).

| Corner | Earliest safe change (ns) | Limiting path | Latest safe arrival (ns) | Limiting path |
|---|---|---|---|---|
| `typ_1p20V_25C` | 0.01560 | `raw_in → _842_/D` | 122.46815 | `enable → u_conditioner/_685_/D` |
| `slow_1p08V_125C` | **0.07507** | `raw_in → _842_/D` | **121.10704** | `enable → u_conditioner/_685_/D` |
| `fast_1p32V_m40C` | 0.00308 | `raw_in → _842_/D` | 123.32498 | `enable → u_conditioner/_685_/D` |

Evidence for the two bounds: `edge-inside` applies them 0.01 ns inside and
has no violation at any corner; `edge-outside` applies them 0.01 ns beyond
and violates at the slow corner (hold: `raw_in` and `ring_in[*]`; setup: five
conditioner registers from `enable`). Its `worst_setup_path.stages` gives the
limiting setup path cell by cell. Per-port limits are in `summary.json`
(`register_limits`).

Input-to-output paths are found one input at a time (`thru-<port>`) and listed
with their min and max delay in `summary.json` (`input_to_output`); the
clock-to-output window of every output bit is in `clock_to_output`
(`probe-out`). The checker reapplies the budget and control constraints to
the probe results and checks the worst setup and hold slack at each
timed port against the corresponding report. See the host requirement and
output windows in [`rtl/README.md`](../rtl/README.md), "I/O timing of the
routed digital partition".

**The fast-corner control, and the bench's 0.16 ns.** `control` is the budget
run at the fast corner with every input min arrival at 0. It **violates
hold** on four endpoints: `raw_in`, `ring_in[0]`, `ring_in[1]` and
`ring_in[2]` into their first synchronizer flops, by 0.00267 to 0.00308 ns.
`raw_in → _842_/D` is a single wire with 0 ns delay. In the fast SDF the
clock reaches `_842_/CLK` through three buffers whose rising minimum arcs
sum to 0.155 ns and whose rising maximum arcs sum to 0.163 ns. Subtracting
the 0.160 ns magnitude of the flop's negative hold time from the maximum
clock delay gives about 0.003 ns of required input delay. The delay-annotated
simulation samples `D` when `CLK` arrives, so its threshold is the clock
arrival alone, which is the "less than 0.16 ns" the bench saw. STA includes
the flop's negative hold time.

**Not covered.** `rst_n` recovery and removal; clock uncertainty, jitter,
derate and any margin (the limits are the zero-slack points); input slews
other than 0.75 ns and loads other than 50 fF; an integrator's clock tree
skew between the driver, this block and the receiver; any other route or
parameter set. Nothing here ratifies a spec row.

## Delay-annotated simulation of the routed netlist (issue #113, T1 item 7)

One command, from the repository root (PDK `ihp-sg13g2` 0.3.0, an `openroad`
and Icarus 13.0 on `PATH`; about 3 minutes):

```sh
python3 flow/par/sdf_sim.py                 # run only
python3 flow/par/sdf_sim.py --write-record  # and record a passing run
```

It writes one SDF per corner from the routed DEF and SPEF
(`par/request-sdf.json`), runs the digital bench on `par/route/trng_digital.v`
at a 125 ns clock at the slow (`max`) and fast (`min`) corners
(`par/request-sdf-sim-*.json`), and runs a control on a copy of the slow SDF.
`par/sdf-record.json` binds the design inputs, bench, SDF files and reports by
SHA-256; `verification/tests/test_signoff_evidence.py` re-derives it in CI
with no tools.

**Recorded result** (2026-12-28, klt `0.10.6.dev12+g7e828bd94292`):

| Run | Result |
|---|---|
| slow, `max` (`par/sdf-sim-slow.json`, cited for `7.digital`) | 11 of 11 applicable cases passed, `annotated: true`, `partial: true` |
| fast, `min` (`par/sdf-sim-fast.json`) | 11 of 11 applicable cases passed, `annotated: true`, `partial: true` |
| control: every `IOPATH` delay (2887 entries) set to 50 ns | all 11 cases failed |

**Not applicable:** `test_block_fault_acceptance_trace` and
`test_raw_tap_is_never_gated`. Both need a ring liveness cutoff shorter than
the re-run, and the netlist has `C_LIVE = L = 1076` on every ring.

**Dropped SDF entries**, the same count at both corners:

| Class | Entries | What is missing |
|---|---|---|
| `iopath_cond_expression` | 602 | conditional arc delays with an expression condition, removed before annotation |
| `iopath_cond_unsupported` | 20 | simple conditional arc delays, which Icarus discards |
| `timingcheck` | 213 | every setup, hold and width check |
| `zero_delay_alias_port_interconnect` | 2 | zero-delay wires |
| `zero_delay_bus_port_source_interconnect` | 3 | zero-delay wires |
| `zero_delay_internal_bus_net_interconnect` | 504 | zero-delay wires |

**Limits.** Conditional arc delays are not fully represented: each such arc
keeps only its unconditional delay. Icarus drops timing checks, so **setup and
hold still rest on the timing report** (`par/sta.json`), not on this run.

**The bench's feed edge.** The bench top now advances its fed samples and
cycle count on the falling edge. Advancing them on the rising edge is a race
against the routed clock tree: at the fast corner, with the fed values changing
less than 0.16 ns after the edge, a flop can see the next value before its
clock arrives, and the long stream's words differ from the model's. This is a
property of the stimulus. The input requirement of the routed block is
derived from the timing run instead, under "Input and output timing" below,
which also relates it to the 0.16 ns seen here.

A trial before this bench reported `fault` X at the fast corner. That trial's
bench was not committed and the X was **not reproduced**: feed delays swept
from 0 to 0.25 ns after the rising edge gave wrong words or a pass, never an
X. Icarus applies no timing check, so a setup or hold violation cannot itself
produce an X in this simulation. The committed bench shows no X in any case at
either corner.

## Power from simulated switching activity (issue #132)

```sh
python3 flow/par/power_activity.py            # ~1 min; publishes a validated flow/par/power/ record
python3 flow/par/power_activity.py --check    # no tools; CI runs this
python3 flow/par/power_activity.py --stage    # write the generated inputs, and print the klt commands, for a replay
```

Nominal digital-only characterization of the routed partition at the committed
bench parameters (`N = 3`, `K = 4`, `C_LIVE = 1076` per ring): the PWR row's
digital term at its typical deck, and **no whole-block `PWR` verdict**. It
takes `klt` from the pin through `uvx` and

1. runs `flow/par/power_activity_bench.v` on `par/route/trng_digital.v` with
   `klt functional-verification` (Verilog bench, Icarus 13.0), the committed
   slow-corner SDF annotated at `bench.dut` and the committed
   `trng_digital_bench.v` underneath it unchanged. The bench feeds the first
   4096 samples of the digital bench's vector stream (`uniform_samples`, seed
   29029: a healthy source) with `data_ready` high and `stall` low. A monitor
   generated from the netlist counts every change of every one of the DUT's
   997 named net bits and samples each twice per cycle, over 2048 clock edges
   from the edge that accepts the first conditioned word. The 17 words the
   bench logs equal the normative model's.
2. runs `klt sta` on the unchanged `par/route/` DEF and SPEF at
   `sg13g2_stdcell_typ_1p20V_25C`, 125 ns `clk`, 0.75 ns input slew and 50 fF
   on every output (the committed `par/sta.json` setup), with
   `constraints.power_activity_pins`: one entry per matched net, its simulated
   toggles per cycle and duty on every pin of the net. The switching,
   internal and leakage terms are read from the OpenROAD metrics file each
   response names (committed as `metrics-*.json`), because the pinned `klt` reports only `estimated_power_mw`.

The record (`par/power/`) holds the two sim requests and reports, the per-net
activity of each run (`activity-*.json`), the five `klt sta` responses and
their OpenROAD metrics files (`metrics-*.json`), and `summary.json`, which binds them and every input by SHA-256. The `klt sta`
requests are generated from the activity files and not committed; the
summary records each request's hash and `--check` regenerates and compares
it. `--check` also matches each sim report's `provenance.request_sha256` to
its regenerated request and derives the breakdown from the metrics files. A
run works in its own `par/.power-*` directory and publishes only a validated
record; a failed run leaves that directory behind and the record untouched.
The monitor latches any X or Z read on a net at the window's opening, on a
change or at a sample, and the bench fails on one even if the net recovers.
`verification/tests/test_power_activity_evidence.py` runs `--check` and
pins its refusals.

**Recorded result** (2026-12-29; klt `0.10.6.dev12+g7e828bd94292`, OpenROAD
`26Q3-1510-g6cb3f2b704`, Icarus 13.0; PDK `ihp-sg13g2` `fetched:0.3.0`).

*Window.* Edges 1204 to 3251 after the reset (151.06 µs to 407.06 µs, 256 µs):
qualification takes 1076 samples and the first block 128 more. `data_ready`
was high on every edge, 16 words were accepted, and `fault` and `trip_count`
stayed 0. The DUT transferred 401 466 toggles in the window, the clock tree
135 168 of them.

*Activity coverage.* 995 of 995 eligible nets (every SPEF `*D_NET` but
`VDD` and `VSS`) matched by name, 3464 pins overridden, no fallback needed.
`raw_valid` and `raw_bit` are `assign` aliases of `enable` and `raw_s` and are
not DEF nets; the unconnected `u_conditioner/crc_next[*]` are declared only.

| Power at `typ_1p20V_25C`, 8 MHz, 50 fF per output | Switching | Internal | Leakage | Total |
|---|---|---|---|---|
| nominal, simulated activity | 26.22 µW | 146.28 µW | 0.240 µW | **172.7 µW** |
| engine-default activity (`power_basis.activity_source: engine_default`) | 20.38 µW | 132.64 µW | 0.229 µW | 153.3 µW |

The default-activity figure is the `par/sta.json` estimate: the captured
workload raises it by 12.7 %, three quarters of the switching in the clock
tree (the quiescent run below switches 18.84 µW).

*Ingestion.* `power_basis.activity_source` is `pins` with 3464 overrides in
each nominal response. The same toggles, the SPEF totals and the Liberty
pins' largest capacitance give `Σ ½ C V² a f` = 26.29 µW, 1.0027 times the
engine's switching (quiescent: 1.00001; 2× clock: 1.0027): the engine
switches what the simulation counted. The 33 clock nets toggled exactly
twice per cycle at a duty of 0.500; the engine takes a clock net's activity
from the clock definition, and a per-pin override on a clock net changes
nothing (run `clockzero`, below, equals nominal).

*Controls*, same route, loads and Liberty.

| Run | Switching | Total | Against nominal |
|---|---|---|---|
| `quiescent`: `enable`, `raw_in`, `ring_in` low, the nominal window's edges | 18.84 µW | 148.5 µW | switching × 0.718, lower |
| `clock2x`: nominal activity at a 62.5 ns clock | 52.45 µW | 345.2 µW | switching × 2.000, higher |
| `clockzero`: nominal activity with the clock tree's pins at 0 | 26.22 µW | 172.7 µW | unchanged |

*Outputs in the window.* Toggling: `raw_bit` (1000 toggles, duty 0.493),
`data[31:0]` (9 to 25 toggles each), `data_valid` (32). **Static: `raw_valid`
(held high while enabled), `fault`, `fault_src[2:0]` and `trip_count[15:0]`,
21 of the 55 output bits.** The PWR row's all-outputs-toggling condition is
therefore not met by a healthy block: these bits move only on a trip.

**Limits.**

- Digital partition only, at one deck, clock and load set: no corner
  envelope, no analog term, no roll-up, no `PWR` verdict.
- Timing annotation is the committed slow-corner SDF's `max` triplet under
  Icarus, partial as in "Delay-annotated simulation" above (602 conditional
  arcs, 20 unsupported conditions, 214 timing checks, 509 interconnects
  dropped): glitch activity is what Icarus transports through the retained
  arcs, not a characterized figure. A zero-delay capture is not recorded.
- One stimulus: the data-path share depends on the stream, the clock tree's
  does not. The quiescent control is the disabled block (`enable` low), the
  one steady state this design has with its inputs static: an enabled block
  with a static source trips its liveness and APT tests inside 1076 samples.
- The hand sum reproduces the switching term only; the internal term is the
  Liberty's, driven by the same activity, and is not cross-checked.
- Under `iverilog -ginterconnect` a net that also feeds a top-level port
  aborts `vvp` 13.0 when read by name; the monitor reads every net at its
  driving pin for that reason.

## Structural power delivery (T1 item 11)

**Every `klt place-and-route` request in this directory carries a `power`
block, and every digital claim built on one is gated on three reads, not
one.** Without `request.power`, `klt place-and-route` still reaches
`target_stage: "route"` and reports `status: "ok"` having run no `tapcell`,
no `global_connect`, no `pdngen` and no filler placement — the routed DEF
has no `SPECIALNETS` section at all, and gate-level LVS still reports
`match`, because a signal-only compare has nothing to say about power. That
is the exact shape `sky130-fpga#41` and `sky130-usb2-phy#59` shipped with.

**`power.row_rail.emitted: true` in a response is not evidence of a PDN
either.** It is a `sky130_fd_sc_hd`-only routing-obstruction fallback
(klayout-tools issue #1442): a real, drawn row-rail shape that keeps the
router from treating a standard cell's own `VPWR`/`VGND` rail as open space
even when `request.power` was omitted entirely. It draws no strap grid, runs
no `tapcell`, and inserts no filler — `emitted: true` only means the
fallback fired, never that a PDN exists.

Record all three checks for the same routed digital revision:

1. **`power.pdn: true`** in the routed P&R response. On the pinned
   `sg13g2_stdcell` library, require `power.tapless: true` and
   `power.tapcell_master: null`. The
   [SG13G2 PDN preset](https://github.com/2AMLogic/klayout-tools/blob/7e828bd942921e45841a7eec6bd02011212700d8/docs/cli/place-and-route.md#sg13g2_stdcell-a-supported-pdn-with-no-tapcell-step-issues-1784-2441)
   (`"power": {"preset": "sg13g2"}`) provides the Metal1 rails and
   TopMetal1/TopMetal2 straps for this library.
2. **`power_connectivity.status: "match"`** in a `klt lvs` response — which
   requires `reference.form: "gate-level-verilog"`, the only reference form
   for which `klt lvs` runs the power/ground half of the compare at all.
   Gate on **both** `status` and `power_connectivity.status`; the exit code
   reflects the signal verdict only.
3. **A `klt erc` supply and tie read** on the routed GDS. Declare
   `power_net` and `ground_net` as supplies over all strap layers.
   Include the well/substrate checks with the actual tie geometry and its
   intended supply nets. Require one electrical island per supply,
   zero supply shorts, and zero `missing_tie`. Keep the tie declarations
   with the report so the checked coverage can be inspected.

The pinned standard-cell library has no separate tap or endcap masters.
Inspect the actual cell GDS for body ties before routing. If they do not
cover the design, include verified tie structures and check them on the
routed layout before closing the PDN row.

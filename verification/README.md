# verification

cocotb testbenches. Recorded results are append-only evidence.

## What is here

| Path | What it is |
|---|---|
| `health_model.py` | Independent reference models for the NIST SP 800-90B §4.4 health tests (`RepetitionCountTest`, `AdaptiveProportionTest`, `HealthMonitor` with the smoke fixture's sticky flags), the cutoff formulas `c_rct` / `c_apt`, and the reproducible fixture streams (`uniform_bits`, `periodic_bits`, `stuck_bits`). Written from the standard's rule. |
| `health_test_fixture.json` | The smoke-only window, assumed min-entropy, `alpha` and cutoffs shared by the reference model and cocotb bench, plus the three streams the bench drives. |
| `health_test/test_health_test.py` | The cocotb bench for `rtl/trng_health_test.v`. Runs only inside a simulator (`verification/smoke.py`); `conftest.py` keeps pytest out of this directory. |
| `smoke.py` | The digital smoke runner: compiles the RTL with Icarus, runs the bench, reports JUnit counts. |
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

## Test entry points

From the repository root:

```
python3 -m unittest discover -s verification/tests -t verification/tests   # PDK-free, simulator-free
python3 verification/smoke.py                                              # cocotb + Icarus; no PDK
python3 verification/smoke.py --require-tools --json
```

`tests/` also runs under pytest (`python3 -m pytest verification/tests`).
One test in `tests/test_digital_smoke.py` runs the real bench and skips,
with a reason, when cocotb or Icarus is absent; the runner itself skips
with `SKIP: cocotb bench -- <what is missing>` and exit 0, or fails with
exit 1 under `--require-tools`. Any failing, erroring or skipped cocotb
test fails the smoke, as does a fixture whose cutoffs disagree with their
derivation formulas. Build artifacts go to `verification/_build/`
(git-ignored).

## Versions verified

cocotb 1.9.2 with Icarus Verilog 13.0, 2026-12-15. cocotb 2.0.1 with Icarus
Verilog 13.0, 2026-12-16 (`TESTS=4 PASS=4 FAIL=0` on each). The bench and
the runner use only the API cocotb 1.9 and 2.x share (`Clock(signal,
period, "ns")`, the `cocotb.runner` / `cocotb_tools.runner`
`get_runner("icarus")` pair).

The one difference that matters is in how the runners render a define:
cocotb 1.9's Icarus runner interpolates it as `-DNAME=<value>`, while
cocotb 2.x's serialises it as a SystemVerilog literal and quotes a `str`.
Before issue #13 was fixed `smoke.py` passed the cutoffs as `str`s, so on
2.0.1 the RTL was built with `C_RCT` equal to the *string* `"41"` -- the
packed ASCII constant 13361 -- and only the healthy case passed, vacuously.
`smoke.py` now passes them as `int`s, and the bench first requires the
DUT's `C_RCT` / `C_APT` / `W` to read back as the fixture's integers, so a
DUT built against any other values fails every case naming them.

On this host cocotb 2.1's Icarus VPI module could not load (re-observed
2026-12-16): it links against `libvpi_shim.so`, which this Icarus build
does not ship.

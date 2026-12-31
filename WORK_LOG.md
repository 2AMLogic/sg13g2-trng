# Work Log

Chronological record of completed work in this repository, maintained by the Guide role.

Entries are grouped by date, newest first. Each entry references the merged PR or closed issue.

<!-- Maintained automatically by the Guide triage agent. Manual edits are fine but may be overwritten. -->

## Archives

## Entries

### 2026-12-31

- **PR #145**: Share the SG13G2 simulator prerequisite check between analog runners
- **PR #143**: refactor(sim): share the fragment parameter scanner
- **PR #144**: test: share report editing and SHA-256 rebinding in the negative controls
- **PR #142**: refactor(sim): share atomic scratch workspace creation
- **PR #140**: docs: update roadmap with measured digital results and tracker holds
- **Issue #135** (closed): Share the SG13G2 simulator prerequisite check between analog runners
- **Issue #124** (closed): Share SPICE fragment parameter scanning between the two bench builders
- **Issue #137** (closed): Share report editing and SHA-256 rebinding in the I/O timing and power negative controls
- **Issue #141** (closed): Share atomic scratch directory creation across the simulation CLI, smoke test and bench runs
- **Issue #139** (closed): Bring ROADMAP.md up to date: RATE throughput, digital power and post-route timing simulation are measured

### 2026-12-29

- **PR #133**: feat(flow): run the PDK's own DRC decks on the routed digital block
- **PR #134**: feat(flow): measure digital power from simulated switching activity (#132)
- **PR #130**: feat(flow): input and output delay budgets for the routed digital block
- **PR #129**: refactor(harness): remove unused synthetic stuck_bits and periodic_bits
- **PR #119**: fix(bench): limit each sampler sweep to the ring's own half-period; re-measure l050-3s-ob
- **Issue #132** (closed): Measure digital power from real switching activity on the routed netlist
- **Issue #131** (closed): Run the PDK's own DRC decks on the routed digital block
- **Issue #128** (closed): Add input and output delay budgets to the routed digital block's timing run
- **Issue #115** (closed): Limit the sampler sweep to the ring's own half-period, and re-measure the three-stage output-stage ring
- **Issue #111** (closed): Signal: 200-draw sampler mismatch campaign record 20261228-090625-3af71b6 lands (park signal for #104)
- **Issue #72** (closed): Remove unused bitstream helpers from the analog harness (grade_bits, synthetic stuck_bits and periodic_bits)

### 2026-12-28

- **PR #123**: test(verification): import evidence helpers directly in conditioner-study tests
- **PR #122**: Simulate the routed digital netlist with extracted delays (T1 item 7)
- **PR #121**: feat(sim): supply-ripple record: free at 30 mV, the large-tone control does not lock; pin fleet workers to one thread
- **PR #118**: feat(signoff): cite the routed digital layout for T1 items 2, 3, 4 and 11
- **PR #117**: ci: attest repository hygiene for both signoff partitions
- **PR #110**: docs(sim): record the 20-seed re-run of the sampler mismatch campaign with the widened search (#104)
- **PR #109**: feat(sim): supply-ripple bench: does the starved ring lock to a supply tone?
- **PR #108**: feat(bench): measure the output-stage ring candidates on both cell benches (Closes #103)
- **PR #107**: feat(sim): the sampler mismatch search follows the window past its grid and fits its spread (#104)
- **Issue #120** (closed): Import the evidence helpers directly in the conditioner-study tests
- **Issue #116** (closed): Attest repository hygiene for T1 item 10
- **Issue #114** (closed): Run the supply-ripple bench and commit its first record
- **Issue #113** (closed): Simulate the routed digital netlist with extracted delays (T1 item 7, digital)
- **Issue #112** (closed): Cite the routed digital layout in the signoff manifest: items 2, 3, 4 and 11 of the digital partition
- **Issue #105** (closed): Build the supply-ripple bench that shows whether the rings lock to an injected tone
- **Issue #103** (closed): Run the measurements issue #79 left undone: the ring with an output stage, on both cell benches

### 2026-12-26

- **PR #101**: Extract the shared sampler fixtures so the mismatch tests load independently
- **PR #99**: ci: let unittest discovery decide which test suites run
- **PR #98**: Share the netlist and PDK fixtures in the gate-level and throughput tests
- **PR #95**: fix(verification): read the klt_install pin through one strict reader
- **Issue #100** (closed): Extract shared sampler fixtures so mismatch tests can load independently
- **Issue #86** (closed): Remove the generic harness.cli experiment runner, which has no experiments to run
- **Issue #96** (closed): Use unittest discovery directly instead of scanning test files in CI
- **Issue #97** (closed): Share the netlist and PDK fixtures in the gate-level and throughput tests
- **Issue #93** (closed): Read the klt_install pin through one strict reader: the functional-verification copy accepts duplicate keys

### 2026-12-25

- **PR #94**: design(ring): add three output-stage candidates for l050-3s and register them
- **PR #87**: study: cost of a serialized AES-CBC-MAC conditioner in sg13g2_stdcell (#82)
- **PR #92**: Prove the trng_digital netlist equivalent to its RTL and bind the proof to both hashes
- **PR #91**: feat: place and route trng_digital with a power grid and record the three PDN checks
- **PR #90**: test: share the duplicated helpers between the flow and signoff evidence tests
- **PR #88**: fix(sim): share one TraceError so run_bench's abort path catches both
- **Issue #79** (closed): Measure two output stages for the three-stage l050-3s ring with both cell benches
- **Issue #82** (closed): Estimate the area of a serialized AES-CBC-MAC or SHA-3 conditioner in sg13g2_stdcell
- **Issue #81** (closed): Prove the trng_digital netlist equivalent to its RTL and bind the proof to both hashes
- **Issue #80** (closed): Place and route trng_digital with a power grid and record the three PDN checks
- **Issue #89** (closed): Share the duplicated helpers between the flow and signoff evidence tests
- **Issue #84** (closed): Merge the two TraceError classes in sim/harness so run_bench's abort path catches both

### 2026-12-24

- **PR #77**: Measure the starved-ring re-sizing sweep and propose DR-0002 (#67)
- **Issue #67** (closed): Re-size the starved ring cell so the entropy floor needs six rings or fewer
- **PR #75**: feat(sim): record the first sampler mismatch campaign and let it resume (issue #68)
- **PR #74**: feat(sim): size the mismatch campaign to the fleet (job cap, recorded repeat); campaign record in progress
- **Issue #68** (closed): Measure how local mismatch moves the sampler's resolution window at the three fixed tuples
- **PR #71**: feat(sim): add the sampler-aperture mismatch mode (issue #68)
- **PR #70**: refactor: drop three test-only helpers from the jitter estimator
- **Issue #69** (closed): Remove three test-only helpers from sim/harness/jitter.py

### 2026-12-23

- **PR #65**: fix: have analog bench loaders use the settings they validate
- **Issue #64** (closed): Have the analog bench loaders use the settings they validate

### 2026-12-22

- **PR #63**: perf: stream wrdata rows instead of reading each file whole
- **PR #62**: perf: read analog deck outputs where klt collected them
- **PR #60**: test: shorten delivered-density waveforms, compare DC shift by ratio
- **PR #58**: refactor: share one run scaffold between the analog benches
- **Issue #61** (closed): Stream wrdata text rows to reduce peak memory in analog waveform readers
- **Issue #59** (closed): Read analog bench outputs directly from the klt unit directory
- **Issue #57** (closed): Shorten two delivered-density unit tests that take 79 s of the 168 s sim suite and peak at 4.3 GiB
- **Issue #54** (closed): Share one run scaffold between the jitter-energy and sampler-aperture benches: the two run_bench copies have drifted
- **PR #55**: test: cite the digital partition's evidence in the signoff manifest
- **Issue #53** (closed): Cite the digital partition's committed evidence in the signoff manifest and add the missing klt functional-verification report
- **PR #51**: docs: say why the first throughput record is superseded
- **Issue #50** (closed): The first throughput record is superseded with no record or text saying why
- **PR #48**: test: count the netlist's sustained conditioned throughput
- **Issue #47** (closed): Measure sustained conditioned throughput on the gate-level netlist over 10^6 sample periods (RATE row)

### 2026-12-21

- **PR #45**: docs: write the roadmap

### 2026-12-20

- **PR #43**: test: run the digital bench on the mapped netlist at gate level
- **PR #41**: fix: bind STA evidence to requested analysis settings
- **Issue #42** (closed): Gate-level simulation of the committed trng_digital netlist against the cocotb digital bench
- **Issue #39** (closed): Bind the committed STA record to the request's analysis settings, not only its hashed inputs
- **PR #38**: feat: sg13g2 synthesis and 3-corner STA evidence for trng_digital
- **Issue #36** (closed): Synthesize trng_digital to sg13g2_stdcell and record multi-corner klt sta evidence (T1 items 1 and 5 digital)
- **PR #33**: feat: add candidate sampler cell and paired setup/hold aperture bench with its first record
- **PR #32**: feat: add the TRNG digital partition with its normative model and fault-trace bench
- **Issue #31** (closed): Add custom sg13_lv sampler cell and paired setup/hold aperture bench across the three fixed PVT tuples
- **Issue #29** (closed): Add block digital top RTL, normative fault-recovery model and cocotb trace bench (rows IF and HT)

### 2026-12-19

- **PR #27**: feat: characterize starved-ring jitter energy at three PVT tuples
- **PR #26**: feat: add CRC-32 conditioner RTL, normative model and cocotb bench
- **Issue #24** (closed): Jitter-energy bench, first slice: candidate starved delay cell, calibrated transient-noise deck, and a and E_cycle at the three fixed tuples
- **Issue #23** (closed): Conditioner: CRC-32 128:32 RTL, normative model and cocotb bench with the DR-0001 known-answer vector (row COND)

### 2026-12-17

- **PR #21**: test: inject a missing tool into the require-tools smoke CLI test
- **PR #18**: Bump Repo Skills 0.29.15 -> 0.29.20
- **Issue #19** (closed): Make the missing-tool CLI test deterministic without rerunning the digital bench

### 2026-12-16

- **PR #16**: ci: run the digital smoke bench with pinned cocotb and Icarus
- **PR #7**: docs: add target spec and DR-0001 for the SG13G2 TRNG
- **Issue #1** (closed): Draft and ratify the target spec
- **PR #14**: fix: pass health-test defines as ints for cocotb 2.x runners
- **Issue #13** (closed): Digital smoke misses three fault cases with cocotb 2.0.1 and Icarus 13.0
- **PR #11**: feat: submit multi-point grids to the fleet as one klt sim request
- **PR #10**: feat: seed ngspice statistical draws and replay the mismatch point
- **PR #6**: feat: add SG13G2 harness binding, estimators and health-test smokes
- **Issue #8** (closed): Add a klt sim batch backend to the sim/ harness runner
- **Issue #9** (closed): Make agauss mismatch / Monte Carlo draws reproducible before recording them as evidence
- **Issue #3** (closed): Bootstrap block-specific simulation and verification harness extensions

### 2026-12-15

- **PR #5**: feat: add signoff manifest, CI workflow and repo-hygiene checks
- **Issue #2** (closed): Bootstrap T1 item 10 signoff manifest and CI workflow

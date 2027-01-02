# sim-harness-core

The generic ~40% of an analog canary's `sim/` harness — PDK resolution, the
classic five-corner MOS sweep, fragment-based ngspice deck composition, and
append-only evidence recording. Scaffolded by `everyblock/scaffold.sh` into
`sim/harness/` for the `analog` and `mixed-signal` variants (block and chip
kind alike), so a new canary starts from working generic mechanics instead
of re-deriving the split between generic and block-specific by hand-reading
an existing canary's `sim/harness/` package end to end.

**Do not fork or vendor a sibling canary's harness wholesale.** Read one for
reference — `2AMLogic/gf180-sar-adc`'s `sim/harness/` is the implementation
this package was distilled from — but this package *is* the generic core
already extracted from that reading. Extend it in place per block; don't
re-derive it.

## What's here

| Module | Generic core covers |
|---|---|
| `pdk.py` | PDK discovery: env var / `PDK_ROOT` / `sim/pdk.local.json` / `sim/pdk.json` / built-in search-root resolution order. PDK name, variant scheme, and model-file paths come from `sim/pdk.json` (block-authored config, not part of this package) rather than being hardcoded. |
| `corners.py` | The classic five MOS process corners (`tt`/`ff`/`ss`/`fs`/`sf`) as the default corner set, plus the PVT-grid arithmetic (`Corner`, `PvtPoint`, `build_grid`, `supply_points`, `resolve_corners`), the `Corner.statistical` marker for corners whose sections draw random variates, and the `sabotage()` negative control. |
| `toolchain.py` | Toolchain pin/drift checking against `sim/toolchain.json` (PDK version, ngspice floor, Python floor). Fully generic already — no block-specific content. |
| `testbench.py` | The `tb.json` manifest schema: netlist-fragment discipline (forbidden directives and reserved PVT parameter names the harness owns), `checks` validation, `netlist_provenance` semantics. Fully generic already. |
| `runner.py` | `compose_deck()` — assembles one complete ngspice deck from a testbench fragment, the resolved PDK's models, and one PVT point's corner sections. `stage_point()` / `result_from_output()` — write that deck, and grade one run of it from what the engine printed; the one grading every backend shares. `run_point()` / `run_grid()` execute it and parse measurements; `run_grid` routes a one-point grid to the local `ngspice -b` and a multi-point grid to the batch fleet as one `klt sim` request ("Batch backend" below). A `seed` pins the deck's `agauss`-style draws and captures the resulting draw set (see "Seeding mismatch and Monte Carlo draws"). |
| `klt_request.py` | The `klt sim` batch backend's contract: the local/batch routing rule, deck-list request composition, the submit command line (with `--wait-for-capacity`), and the fleet report's dispatch record and per-unit reader. Generic in content — nothing in it knows a PDK, a corner or a measurement — though the scaffold does not ship it. |
| `evidence.py` | `BaseExtensions` — an open, unstructured evidence-record extension slot (`extra` dict + `notes`), so a fresh block has a working evidence path before it has ratified its own schema. |
| `report.py` | Record-id minting (`<YYYYMMDD>-<HHMMSS>-<short-sha>`) and exclusive reservation of the record's `corners/<record-id>/` evidence bundle (raw per-point logs and composed decks, `INCOMPLETE` until the record is written), grid summaries, per-axis sensitivity, spec-check evaluation, and an append-only Markdown writer. |
| `strict_json.py` | The `object_pairs_hook` both file loaders (`tb.json`, `toolchain.json`) decode through, refusing an object that declares the same key twice — the stdlib decoder would otherwise silently keep only the last value. Fully generic already — no block-specific content. |
| `cli.py` | `list` / `run` / `selftest` subcommands wiring the above together; `run --seed N` records a statistical corner reproducibly and refuses to record one without a seed. |

Every module's docstring opens with a `GENERIC CORE` paragraph (what it is
safe to use unmodified) and, where one exists, an `EXTENSION POINT`
paragraph (what a block is expected to add, and how). Read those before
editing — they say which changes belong in *this* package versus which
belong in a block-specific replacement or subclass.

## Extension points — what a block layers on top

This core deliberately does not know:

- **This PDK's device model section names**, beyond the assumption that a
  `tt`/`ff`/`ss`/`fs`/`sf` sweep is the useful default (`corners.py`). Most
  open PDKs' ngspice model libraries use exactly these section names for the
  MOS family; if this PDK's do not, edit the `sections` tuples on
  `corners.CORNERS`' built-in entries — that is the one PDK-specific edit
  most blocks need before their first run.
- **Block-specific corners.** A capacitor-dominated block (e.g. a SAR ADC's
  CDAC) or a resistor/BJT-dominated one (e.g. a bandgap) needs corners this
  core does not define. Call `corners.register_corner()` /
  `register_corner_set()` to add them without editing the built-in set.
- **Block-specific evidence-schema fields.** Once a block has ratified its
  own evidence convention (which fields every record must carry — FFT
  metadata, linearity methodology, Monte Carlo convention, whatever this
  block's spec doc names), replace `evidence.BaseExtensions` with a subclass
  or a fresh dataclass carrying named, *validated* fields instead of routing
  everything through the generic `extra` bag. See
  `2AMLogic/gf180-sar-adc`'s `sim/harness/evidence.py` for a worked example:
  five named extension groups, each with its own required-field and
  allowed-value validation.
- **Block-specific netlist injection ahead of the testbench.** A block
  needing PDK-variant-bound subckt aliases (the SAR-ADC reference's MIM
  capacitor wrapper is the worked example) passes an `extra_subckts`
  callable to `runner.compose_deck()` / `run_point()` / `run_grid()` rather
  than editing `compose_deck()` itself.
- **A rendered Markdown record layout beyond the plain one in
  `report.render_markdown()`.** `report.build_record()` already returns
  everything a richer renderer needs (grid, summary, sensitivity,
  evidence, environment, and a `reconciliation` block comparing the
  requested PVT points with the supplied results); replace only the rendering function once a
  block's evidence convention wants a specific layout (a toolchain-drift
  banner, a rendered per-axis sensitivity table, etc.).

## Result reconciliation

`report.build_record()` requires a nonempty requested grid and exactly one
result per requested PVT point, matched on actual (process, temperature,
supply) identity rather than rounded artifact names. Missing, duplicate and
unexpected results, or an empty grid, give `status: "error"` (never `pass`)
with counts and samples under `record["reconciliation"]`; raw results,
error records and completed-point statistics are still recorded. Result
order does not matter.

`run` applies the same reconciliation to its exit code. A recorded run
exits 0 only when its record's status is `pass` or `characterized`, so the
exit code and the record verdict always agree. A `--no-write` run, which
saves no record, also requires complete reconciliation, all points ok and
every limit met. A mismatch prints its problems and sample identities to
stderr and exits 1. A recorded run still writes its error record first.

## Configuration this core reads (block-authored, not shipped here)

- `sim/pdk.json` — required. `{"name": ..., "default_variant": ...,
  "model_lib": "path/relative/to/variant/dir", "design_include": "...",
  "search_roots": [...]}`. See `pdk.py`'s module docstring for the full
  shape. Discovered install dirs (env var, `PDK_ROOT`, `search_roots`) are
  anchored to an absolute, lexically normalized path (`os.path.abspath`; no
  symlink resolution) against the cwd at discovery time, so a relative root
  such as `PDK_ROOT=../pdks` keeps working when ngspice runs in its own
  workdir. The `.include`/`.lib` lines in the deck are always absolute.
- `sim/pdk.local.json` — optional, git-ignored, same shape, overrides
  `pdk.json` per-machine.
- `sim/toolchain.json` — optional. `{"pdk_version": "...",
  "ngspice_min_major": N, "python_min": "3.11"}`. Absent means "nothing
  pinned" (reported, not a failure), as does a file holding only
  `_`-prefixed commentary keys. Present keys are validated before any drift
  comparison: unknown non-`_` keys, a blank or non-string `pdk_version`, an
  `ngspice_min_major` that is not a positive integer (null, boolean,
  fractional all rejected) and a `python_min` that is not a dotted numeric
  version are a `PinsError` naming the file and field; `run` exits 1 with
  that diagnostic before simulating or reserving a record. Mappings passed
  to `toolchain.check()`/`summary()` are validated the same way. A file that
  declares the same key twice — `_` commentary keys included — is likewise
  rejected at parse time, naming the file and the duplicate key
  (see `strict_json.py`).
- `sim/<experiment-slug>/testbench/tb.json` — one per experiment. See
  `testbench.py`'s module docstring for the manifest schema.

  Numeric fields are validated when the manifest loads, with errors naming
  the field: `nominal_supply_v` must be a finite number > 0;
  `supply_tolerance` a finite fraction with 0 <= tol < 1; `temperatures_c` a
  non-empty array of finite numbers; every `checks` limit (`min`, `max`,
  `*_spread_pct`, `*_spread_pct_by_axis` values) a finite number. Booleans,
  strings, `NaN` and `Infinity` are rejected. A measurement that parses to a
  nonfinite value (e.g. `1e999`) fails its simulation point; the log is kept.
  A `tb.json` that declares the same key twice — at the top level, in a
  `checks` entry or inside a `*_by_axis` map, even when both values are
  identical — is rejected when the manifest is parsed, naming the file and
  the duplicate key (see `strict_json.py`); the decoder would otherwise
  silently keep only the last value.

  `analyses` (default `["op"]` when omitted) must be a non-empty array and
  `options` (default none) an array, each of non-blank strings; a bare
  string, object, `null`, non-string or blank entry is rejected at load,
  naming the manifest, field and entry index, before any simulator launch.
  Entries are full ngspice command / option text (e.g. `"tran 1n 100n"`);
  there is no command allowlist.

  Top-level keys are a closed set (`testbench.MANIFEST_KEYS`): an unknown
  key (`temperaturs_c`, `chekcs`, `corner`, ...) is rejected at load, naming
  the manifest, the unknown fields and the supported keys, so a typo cannot
  silently fall back to a default. Block-specific data goes in the `evidence`
  block (`evidence.from_manifest`); a block that deliberately reads extra
  top-level keys passes `testbench.load(dir, extra_keys=("my_key",))`.

  The netlist fragment keeps its own `.param` support under a **scope
  rule** (product#287): a *top-level* assignment to one of the three
  harness-owned names (`vdd_val` / `vdd_nom` / `temp_c` — any letter case,
  several assignments per directive, split across `+` continuation lines)
  is rejected when the manifest loads, before anything is frozen,
  reserved or launched — and again at deck composition, so a hand-built
  Testbench cannot bypass it — naming the fragment path and line, because
  it competes with the definition the harness emits ahead of the fragment
  include and would make the recorded PVT tuple ambiguous. Everything else
  stays supported: ordinary custom parameters, expression or comment
  *uses* of the reserved names (`.param ratio='vdd_val/2'` reads the
  harness's value), and subcircuit-local parameters — a `.param` inside a
  `.subckt` ... `.ends` body, or on the `.subckt` line itself. Move an
  intended supply/temperature choice to `nominal_supply_v` /
  `supply_tolerance` / `temperatures_c`, whose manifest `params` collision
  check this extends.

  A corner-matrix manifest must also carry at least one executable limit in
  `checks`; omitted, empty and description-only checks are rejected at load
  time (before any simulator launch or evidence reservation). A
  measurement-only experiment declares `"evidence": {"record_kind":
  "characterization", "data_provenance": "..."}`; its successful report reads
  `CHARACTERIZED` (status `characterized`), never "all spec checks satisfied".

## Running it

From `sim/`:

```
python3 -m harness.cli list
python3 -m harness.cli run <experiment-slug> --corners mos
python3 -m harness.cli run <experiment-slug> --corners tt_mismatch --seed 42
python3 -m harness.cli selftest <experiment-slug>
```

The `--seed` line is the one a corner that draws random variates needs
before its result may be recorded; see "Seeding mismatch and Monte Carlo
draws" below. `run` takes `--backend auto|local|batch` for where the grid
runs; see
["Batch backend"](#batch-backend-a-multi-point-grid-as-one-klt-sim-request)
below. `run` and `selftest` use the SG13G2 release marker, corner mappings
and OSDI prelude. `selftest` always runs its two grids on this host.

### Which corners a run uses

`run` and `selftest` pick their process corners in this order:

1. `--corners a,b,...` on the command line, when given — an explicit
   override, always authoritative;
2. otherwise the testbench manifest's `corners` array (`tb.json`), e.g.
   `"corners": ["mos"]` or a set the block registered with
   `register_corner_set()`;
3. otherwise, when the manifest has no `corners` key, the generic
   `corners.DEFAULT_CORNER_SET` (the five MOS corners).

An empty selection (`--corners ""`, `"corners": []`, a blank name) or a name
that is neither a registered corner nor a registered corner set is refused
with a one-line `error:` and a nonzero exit (2 for a bad selection, 1 for a
malformed manifest) *before* the PDK is resolved, any simulator worker
starts, or any evidence is written. `selftest` additionally needs at least
two corners with different model sections, since one corner cannot show that
corner switching takes effect.

### Toolchain preflight (`run` and `selftest`)

Both commands run the same pin preflight against `sim/toolchain.json`, after
corner selection and PDK resolution and before any scratch workspace is
allocated or grid launched. Malformed pins exit 1; drift (PDK revision
mismatch or unknown revision, ngspice below the floor or unparseable, Python
below the floor) exits 3, with zero simulator calls. A missing or
comment-only pin file keeps the unpinned semantics. `--allow-toolchain-drift`
(accepted by both) overrides drift only; `selftest` then prints each drift
and a warning on stderr, since it saves no Environment section, and the
verdict is qualified by it. It never bypasses malformed-pin validation.
`selftest` still writes no evidence record.

**Behaviour change.** Earlier versions of this core
ignored the manifest's `corners` on a plain `run`/`selftest` and always
swept the generic default unless `--corners` was passed. A manifest that
sets `corners` now gets exactly the selection it asks for — check existing
manifests' `corners` values before re-running, since a manifest naming a
smaller (or unregistered) set will now produce a different grid (or a
selection error) than it did before.

### Recording a subset of the PVT matrix

The SG13G2 TRNG matrix requires all five MOS corners (`tt`, `ff`, `ss`,
`fs`, `sf`) at −40, 25 and 125 °C and 1.08, 1.20 and 1.32 V.
`report.matrix_conformance` checks all 45 combinations. If a run adds an
axis setting, it also checks every combination involving that setting.
A **recorded** `run` whose selected points
fall short of that is refused — one-line `error:` naming the gaps, exit 2 —
unless it carries a nonblank justification:

```
python3 -m harness.cli run <experiment-slug> --corners tt,ff \
    --subset-reason "bring-up: slow corners blocked on <issue>"
```

The check runs after corner selection and before the scratch workspace,
evidence bundle or any simulator worker exists, so a refused run leaves
nothing behind. The reason is recorded verbatim as the record's
`Justification:` line; it documents an intentional limitation and does **not**
turn the run into full-matrix evidence — the record still says "Subset of the
mandated PVT matrix" with its gaps, and evidence review judges whether the
reason is adequate. Full-matrix runs need no reason. `--no-write` and
`--sabotage` runs record nothing, so they explore reduced grids freely.

**Behaviour change.** Earlier versions recorded such a subset with
"Justification: (none given)". Scripts that record a reduced matrix must now
pass `--subset-reason` (or `--no-write`, if the run was never meant as
evidence).

**`--supersedes <record-id>`** links a corrected record to the one it
replaces. On a recorded run the value (surrounding whitespace stripped) must
name a finished record of the same experiment, `sim/<slug>/records/<record-id>.md`
— a netlist snapshot or `corners/<record-id>/` bundle alone does not count —
or the run is refused before anything is created (exit 2, error listing the
nearest existing ids). Blank means no supersession; `--no-write` and
`--sabotage` runs skip the check.

### Seeding mismatch and Monte Carlo draws

A corner whose model sections draw random variates -- marked
`statistical` when a block registers it; here the `*_mismatch` twins, whose
`sg13_lv` devices call `agauss` on `w`, `l`, `delvto` and `factuo` -- is one
sample per run, and a sample nobody can redraw is not evidence. Measured on
ngspice-47 (2026-12-16, source at tag `ngspice-47`):

- **An unseeded run is never reproducible.** ngspice seeds its generator
  with 1 at start-up (`src/main.c`) and then again from the *process id*
  (`initw()`, `src/frontend/trannoise/wallace.c`, compiled in by the default
  `WaGauss`) before any deck is read. Two runs of the same deck therefore
  draw different values: the `tt_mismatch` period moved between 317.4 and
  323.2 ps from run to run.
- **`set rndseed=N` does not seed `agauss`.** The netlist random functions
  (`agauss`, `gauss`, `aunif`, `unif`: `inp.c`, `numparam/xpressn.c`,
  `parser/inpptree.c`) call the generator directly. Only the control-language
  random functions (`cmath2.c`) call `checkseed()`, the one reader of the
  `rndseed` variable. `set rndseed=42` and `pre_set rndseed=42` in the
  control block left the draws unseeded (re-measured 2026-12-16), as did the
  same through `.spiceinit` (PR #6).
- **`.option seed=N` does.** `eval_opt()` (`inp.c`) applies it while ngspice
  collects the options, before any subcircuit is expanded and any draw is
  taken, wherever the line sits in the deck. `seedinfo` makes ngspice print
  `Seed value for random number generator is set to N`. `pre_setseed N` works
  as well; a plain `setseed N` in the control block is too late, the circuit
  having been expanded already.

`runner.compose_deck(..., seed=N)` -- and through it `run_point` and
`run_grid` -- writes `.options seed=N seedinfo` into the deck and makes
`listing e` the control block's first command, so the log holds both the
acknowledgement and the expanded deck: every device card with its parameters
evaluated, which is the draw set. `run_point` refuses to call a seeded point
`ok` unless both are in the output, and records the seed, the draw set and
its `draw_set_sha256` on the result.

- `run <slug> --seed N` seeds every point of the grid with `N`. A
  **recorded** run that selects a statistical corner without `--seed` is
  refused (exit 2, before anything is created): its points could not be
  re-derived. `--no-write` and `--sabotage` runs need no seed, and
  `selftest` accepts `--seed` too.
- The record states it three ways: the **Statistical convention** line
  (mechanism and seed), `seed N, draw set sha256 ..., n devices` on each
  point's raw-evidence line, and `(statistical)` beside the corner in the
  matrix. The bundle keeps the deck that carried the seed and the log that
  acknowledged it.
- The manifest's own `options` must not set `seed=` when the harness seeds:
  two definitions would compete, so composition refuses it.

**To reproduce a recorded point**, run its retained deck
(`corners/<record-id>/<corner-id>.spice`) again with the same ngspice build
(`ngspice -b`, from a scratch directory), then compare the acknowledgement,
the device cards of the `listing e` output against the recorded
`draw_set_sha256`, and the measurements against the record. Reproducibility
is scoped to what the seed controls: the same deck on the same ngspice
build. Another build may draw another sequence from the same seed, adding or
reordering devices changes which draw each one gets, and transient-noise
sources are outside it -- `.options seed=` does not make `trnoise`
replayable (2AMLogic/klayout-tools#3957), so a noise bench needs its own
seeding decision before it records evidence.

**A Monte Carlo campaign** uses a distinct seed per sample. A documented
derivation from a base seed (such as `seed + sample_index`) yields a sequence
that is reproducible sample for sample. Pass that sequence as
`monte_carlo_seeds` to `run_grid`. Each sample runs in its own ngspice
process and returns its seed and draw-set digest. The regular `seed`
argument applies the same seed at every point.

`klt sim` reaches the same mechanism from its request surface: a
`monte_carlo` block derives a per-sample seed and writes it as
`.options seed=` ("Seed contract" in its `sim.md`; klt 0.10.6.dev35,
2026-12-16). The limitation this repository had met was in how it tried to
seed, not in the tool.

### Where a run writes

| Output | Location |
|---|---|
| Recorded run's record, netlist snapshot | `sim/<slug>/records/`, `sim/<slug>/netlist-snapshots/` (append-only) |
| Recorded run's per-point logs and retained decks | `sim/<slug>/corners/<record-id>/` (the evidence bundle; `INCOMPLETE` until the record is written) |
| Frozen inputs of a recorded run (exact `tb.json` and netlist fragment bytes) | `sim/<slug>/corners/<record-id>/frozen/` (read-only where the platform allows) |
| Frozen inputs of a `--no-write` / `--sabotage` run and of `selftest` | `frozen/` inside that invocation's scratch workspace (nothing permanent) |
| Executed decks and simulator scratch (`run`) | `<parent>/run-<UTC>-<random>/`, parent = `--workdir` or `sim/<slug>/_build/` |
| `--no-write` / `--sabotage` decks and logs | `<parent>/nowrite-…/` or `<parent>/sabotage-…/` (nothing under `corners/`) |
| `selftest` grids | `<parent>/selftest-…/normal/` and `…/sabotaged/`, parent = `--workdir` or `sim/<slug>/_selftest/` |

Every `run` / `selftest` invocation creates its **own** scratch workspace
under the parent (atomically, with `tempfile.mkdtemp`) before it reserves a
record or starts any simulator, and prints its location as `scratch
workspace: …`. `--workdir` names that parent, not the workspace itself; a
relative path resolves against your current directory. Two concurrent
invocations of the same experiment — even with the same `--workdir` and the
same point ids — therefore never read each other's deck or overwrite each
other's simulator output, so a recorded bundle's deck is always the deck its
run executed. Inside one workspace, per-point files keep their usual
`<corner-id>.*` names. If the workspace cannot be created, the run exits 1
before anything is launched or reserved.

**Frozen inputs (product#229).** `load()` reads `tb.json` and the netlist
fragment once; parsing, validation, the recorded `netlist_sha256` /
`manifest_sha256` and the `netlist-snapshots/<record-id>.spice` header and
body all derive from those captured bytes. Before any point launches, `run`
and `selftest` write them to a run-owned `frozen/` directory (exclusive
create, verified, read-only best effort) and every composed deck
`.include`s that absolute path, so editing `testbench/` mid-run cannot mix
circuit revisions into a grid or make a record hash later bytes. A recorded
run's retained decks therefore point into its own bundle, not scratch. The
include path is absolute at run time; replaying a retained deck from a
moved checkout needs that path rewritten. Invalid manifests or fragments are
rejected inside `load()`, before a workspace, bundle or simulator exists.

**Retention and cleanup.** Workspaces are never deleted automatically, so a
failed or interrupted run's decks, logs and simulator output stay available
for diagnosis. No record links into them — recorded evidence lives only in
`corners/<record-id>/` — so any workspace not in use by a running invocation
can be removed at any time, e.g. `rm -rf sim/<slug>/_build sim/<slug>/_selftest`
when no run is active. Scaffolded repos git-ignore `sim/*/_build/` and
`sim/*/_selftest/`. (Earlier versions reused one `_build/` / `_selftest/`
directory for every run, and wrote disposable logs to `corners/_scratch/`;
those leftovers can be deleted.)

`harness/` needs no third-party dependencies — everything above is Python
standard library, so it runs the same way in a fresh agent container as on a
developer box, once `sim/pdk.json` points it at an installed PDK and
`ngspice` is on `PATH`. A batch run additionally needs the `klt sim` entry
point (`klt` on `PATH`) and the fleet behind it; nothing else.

## Batch backend: a multi-point grid as one `klt sim` request

A grid belongs in a `klt sim` request so it reaches the Spot batch fleet; a
single point stays on this host. `runner.run_grid` applies that rule through
`klt_request.route`:

| Grid | `--backend auto` (the default) | Explicit |
|---|---|---|
| one point | this host: one `ngspice -b`, as before | `--backend batch` sends even one deck to the fleet |
| two or more points | the batch fleet: **one** `klt sim` deck-list request | `--backend local` keeps the whole grid on this host |

The rule is the one `klt sim` applies to its own host default
(`$KLT_SIM_BACKEND`): a single unit does not repay a Spot boot, and an
explicit backend takes precedence. The harness counts each Monte Carlo
sample as one unit, so two samples at one operating point go to batch by
default. A fleet submission passes `--backend batch` explicitly, and a
local run invokes ngspice directly.

**What is submitted.** The harness composes every point's deck itself, so
the fleet gets the *transport*, not `klt sim`'s corner engine: one deck-list
request, written as `klt-request.json` beside the decks in the run's
scratch workspace and run as

```
klt sim klt-request.json --backend batch --wait-for-capacity 600 \
    --format json -o <workspace>/klt --report-out <workspace>/klt/klt-report.json
```

with this shape (`<corner-id>` is the unit id and the deck's file name):

```json
{
  "backend": "batch",
  "models": {"pdk": "ihp-sg13g2"},
  "batch": {"capacity_wait_s": 600},
  "options": {"timeout_s": 300, "ngspice_init": ["set num_threads=1"]},
  "decks": [{"id": "tt_27c_1.20v", "deck": "tt_27c_1.20v.spice", "outputs": ["ro_out.txt"]}]
}
```

`--wait-for-capacity 600` (and the request's own `batch.capacity_wait_s`,
kept equal) makes a vCPU-budgeted launch wait with backoff instead of
failing the step. `options.timeout_s` is the same per-point budget the local
path gives one `ngspice -b`. `options.ngspice_init` pins every worker's
`ngspice` to one OpenMP thread: a fleet worker runs several decks at once,
and an unpinned `ngspice` starts a thread per logical CPU of the whole
instance, so four workers on a 16-vCPU host set 64 threads spinning on 8
cores and every deck crawls. Measured on the fleet on 2026-12-28 (runner
klt 0.10.0, which applies the line but is too old to record it, so the
report's `worker_environment.ngspice_init` reads `null` and the request in
the bundle is the evidence): the same 310 ns deck ran 100 s beside one
neighbour and 6 ns in 400 s beside three; with the line, six 6 ns decks at
six workers ran 3.6 s each. Every unit runs `ngspice -b` verbatim in its
own directory on a worker; its captured stdout/stderr come back and are
graded by the same `runner.result_from_output` as a local run, so a
measurement means the same thing wherever it was taken. The report's
`deck_sha256` is checked against the retained deck, and a point whose unit
errored, timed out or never ran is an `error` / `failed` point carrying klt's
diagnostic — never a silently missing one. A seeded deck travels as composed
(`.options seed=N seedinfo`, `listing e`), and the worker's seed
acknowledgement and expanded listing are held to the same check as a local
run's. Decks that write files name them
in `outputs` (`run_grid(..., outputs=(...))`). Returned files go under
`<workspace>/<corner-id>/`. If one is missing, the point reports every
missing filename and retains the engine log.

**The portable deck.** A deck bound for the fleet cannot carry this host's
absolute PDK paths: `klt sim` ships a deck byte-for-byte and refuses one it
cannot stage (measured on klt 0.10.6: *absolute `.lib` target ... cannot be
staged without modifying the deck*). `compose_deck(..., portable=True)`
therefore spells the model library, the design include and every PDK path in
the `extra_subckts` lines (here the OSDI prelude's `pre_osdi`) as
`$PDK_ROOT/ihp-sg13g2/...`, which the worker expands, and includes the
testbench fragment as `frozen/<filename>` relative to the deck. Scratch
and the evidence bundle carry the same layout. You can validate the
retained request with `klt sim <bundle>/klt-request.json --backend local
--dry-run`. `models.pdk` is the PDK's
variant directory name — the one the fleet image ships — and selects the
image.

**What a record says.** The grid's dispatch rides every result as
`dispatch` into the record's `environment.backend`: `resolved` (`local` or
`batch`), `source` (`flag` for `--backend`, `default` for the routing rule)
and `requested`, and for a batch run the fleet's `job_id`, the
`capacity_wait_s` asked for, the runner's `klt_version` and `engine_version`
and the worker's observed PDK — `None` for whatever the report did not
carry. A recorded batch run also keeps `klt-request.json` and
`klt-report.json` in its evidence bundle, beside the per-point logs and the
portable decks the fleet ran.

**Toolchain pins.** The CLI checks the submitting host before dispatch,
then checks the fleet worker's reported PDK release and ngspice floor before
accepting results. Missing or mismatched worker provenance for either pin
exits 3 and leaves any reserved bundle marked `INCOMPLETE` with its fleet
report. `--allow-toolchain-drift` allows the run and records the pinned and
reported worker values. The Environment section identifies the submitting
host's PDK and ngspice and the worker versions that produced the measurements.

**When a submission fails.** No report — `batch_no_capacity` after the
wait, a refused request, a missing `klt` — raises
`klt_request.KltSimError`. `harness.cli run` prints the error envelope and
exits 1 before any record is written (a reserved bundle is marked
`INCOMPLETE` with the reason), and nothing runs locally instead: a refused
grid is resubmitted, not re-run here. A missing `klt` is refused before a
workspace or a bundle exists.

**Entry points.**

| Entry point | Where the grid runs |
|---|---|
| `python3 -m harness.cli run <experiment-slug-or-deck-dir> --backend auto\|local\|batch` | `auto` by default. From `sim/`, use `ro-smoke/deck --corners tt,ss --backend batch --no-write` to exercise the SG13G2 fixture. |
| `runner.run_grid(tb, pdk, points, workdir, backend=None, outputs=(), submitter=None)` | the same rule in Python; `outputs` names files to collect back, `submitter` replaces `klt_request.submit` |
| `cd sim && python3 -m harness.smoke --backend local` | the smoke's only backend: its three fixture points run here, one `ngspice -b` each, because the stage needs the pinned PDK, an OSDI-capable ngspice and each point's waveform on this host |
| `python3 -m harness.cli selftest <experiment-slug>` | always this host: a diagnostic of the local corner switching |
| `runner.run_point(...)` | always this host: one point, as before |

**Monte Carlo.** Call `run_grid(tb, pdk, [point], workspace,
monte_carlo_seeds=(42, 43), extra_subckts=sg13g2.osdi_prelude)` with a
statistical SG13G2 point such as `tt_mismatch`. The runner creates one
deck per (point, seed) pair and submits them together. Results follow PVT
order, then seed order within each point. Decks, logs and request units
carry a `_seed<N>` suffix. Each result retains its seed and the shared
batch job ID. Pass the sampled `result.point` values as the requested grid
when building a campaign record from a completed run.

**Measured on the fleet (2026-12-16; `klt` client 0.10.6, fleet runner
0.10.0).** The `ro-smoke` fixture's three points through
`run_grid(backend="batch", seed=42, outputs=("ro_out.txt",))`: one
submission, job `klt-sim-29ebc04e7d56`, 88 s round trip, all three `ok`
with the local smoke's measurements (`tt` 320.13 ps, `ss` 390.15 ps,
`tt_mismatch` 319.75 ps) and, for seed 42, the same draw-set digests as
this host's local run (`a5f39452df90…` for the mismatch point), each
noiseless waveform below the jitter floor; worker PDK `ihp-sg13g2` release
`0.3.0`, worker ngspice 47. The same request passes `klt sim --dry-run
--backend batch` with `status: valid` and no warning.

## Why extend in place rather than fork this package per block

The five/eight-corner sweep, the deck-composition mechanics, the
toolchain-drift guard, and the append-only record writer are identical work
across every open-PDK analog canary this scaffold produces. A block that
forks this package and diverges immediately loses the ability to pull a
future core fix (a corrected `sabotage()` self-test, a `toolchain.py` bug
fix) without a manual merge. Extending through the documented extension
points — subclassing, registration functions, injected callables — keeps
that path open.

## Migration: per-point artifact filenames (product#218)

Per-point deck/log names are `<process>_<temp>c_<supply>v.{spice,log}`. The
supply used to be fixed at two decimals, so 1.801 V and 1.804 V both wrote
`tt_27c_1.80v.*` and overwrote each other. The supply now keeps at least two
decimals and as many more (up to six) as the value needs: `1.80`, `1.62`,
`1.98` are unchanged (the default grid's names and order are identical),
while `1.801` becomes `tt_27c_1.801v.*`. Only grids with sub-0.01 V supply
resolution see new filenames. Consumers that rebuild names by hand should
read `corner_id` (or the record's `deck`/`log` links) instead. Already
recorded artifacts are not renamed or rewritten. A grid in which two points
still share an id is rejected up front (`run` exits 2; `run_grid` raises
`corners.DuplicateArtifactError`) before any worker starts.

## Block-specific layer (sg13g2-trng)

Everything above is the generic core. This block adds seven modules beside it
and changes nothing in the core:

| Module | What it adds | Core extension point it uses |
|---|---|---|
| `sg13g2.py` | Binds the generic `tt`/`ff`/`ss`/`fs`/`sf` corners to `cornerMOSlv.lib`'s `mos_*` sections, registers the `*_mismatch` twins and the `smoke` set (`tt`, `ss`, `tt_mismatch`); reads the install's `.fetched-version` as the PDK release; probes ngspice for the `pre_osdi` command; holds the analog runners' shared prerequisite preflight (`prerequisites`, raising `PrerequisiteMissing`). | `corners.register_corner()` / `register_corner_set()`; a `pdk.Pdk` subclass (`Sg13g2Pdk`, so `version` is what `sim/toolchain.json` pins). |
| `entropy.py` | The measurement helpers this block's spec rows are stated in: `crossing_times` / `edge_times_from_wrdata` (edge times from a deck's exported waveform), `jitter_variance` (per-period and accumulated `sigma_k` jitter, with a white-jitter linearity residual), `q_ring` / `h_from_q` (conditional min-entropy under the Gaussian phase model), `mcv_min_entropy` (SP 800-90B §6.3.1 over a bitstream), and the graders `grade_jitter` / `grade_bits`. | None needed: pure post-processing of a run's output. |
| `smoke.py` | The analog smoke: a PDK-free estimator self-check, then the `ro-smoke` deck at the fixture points through the core's `load` / seeded `run_point` / `analyze_results`, with the mismatch point replayed under the fixture's seed; on the `local` backend only (`--backend local`, stated in its report). | `runner.compose_deck`'s `extra_subckts` hook carries the OSDI prelude (`sg13g2.osdi_prelude`); `toolchain.load_pins` / `check` is the pin preflight. |
| `synthetic.py` | Deterministic synthetic traces (white-jitter ring, zero-noise ring, injection-locked ring, biased bitstreams) for the estimator tests and the self-check. | None. |
| `jitter.py` | The jitter-energy arithmetic, simulator-free: the `.noise`-band-integral equivalent density, the `trnoise` amplitude and the delivered density of a recorded sense current, the random-walk rate `kappa**2`, `E_cycle`, the jitter-energy constant `a` with a Student-t interval, the noise-off control grade and the DR-0001 planning window. | None needed: pure arithmetic with closed-form known answers. |
| `jitter_energy.py` | The jitter-energy bench (`sim/jitter-energy/`): calibrates one shunt-current `trnoise` source per ring node against the delay cell's `.noise` band integral, measures what the sources deliver on the deck that runs, runs the transient-noise trials with a noise-off control and writes an append-only characterization record. It also holds the run scaffold the characterization benches share (`BenchRun`, `cli_main`): tuple selection, the prerequisites and the toolchain pins, the scratch workspace and the reserved bundle, each phase's decks, stimulus, logs and `klt` request and report retained in the bundle, the worker-drift check on every phase, and the record's build, write and finalize. | `runner.compose_deck`'s `extra_subckts` hook inlines the design netlist after the OSDI prelude; `klt_request` carries a multi-deck phase to the fleet as one request; `report.build_record` / `write_record` keep the record append-only. |
| `sampler_aperture.py` | The sampler-aperture bench (`sim/sampler-aperture/`): runs the starved ring bare and with the sampler cell attached, sweeps the data-to-clock offset of a rising and a falling ring edge at a coarse then a fine step, and extracts each direction's resolution window from the captured bit and clock-to-Q of every point; reads the cell's energy, data-pin load and leakage and writes an append-only characterization record. Its deck running and fleet routing are `jitter_energy`'s, and so is its run: both benches call `jitter_energy.BenchRun`, so a bundle retains the same files and a worker's toolchain is judged the same way in each. `--mismatch` hands the run to `sampler_mismatch.py`. | The same three extension points, through `jitter_energy`'s run scaffold. |
| `supply_ripple.py` | The supply-ripple bench (`sim/supply-ripple/`, issue #105): the ring on a supply that carries a tone in series with VDD, at ratios `n:m` near `f`, `f/2`, `2f` and the in-band sub-harmonics; the beat-phase lock criterion with a noise-free and a random-walk-scaled noise-on bound; the lock range against amplitude; every 30 mV deck again at half the time step; the health tests' response to a modelled locked and free sampled stream; and the cost of the `INJ` row's sweep. Its deck running and fleet routing are `jitter_energy`'s, and so is its run (`BenchRun`). | `runner.compose_deck`'s `extra_subckts` hook inlines the design netlist; `klt_request` carries the tone decks to the fleet as one request; `report.build_record` / `write_record` keep the record append-only; `verification/health_model.py` is loaded by path for the health tests. |
| `sampler_mismatch.py` | The sampler-aperture bench's mismatch mode (issue #68): seeded local-mismatch draws of the sampler's devices with the ring held at `mm_ok = 0`, each window found by a bracketing search (`WindowSearch`) instead of a sweep, a mismatch-off control search against the control record and an `mm_ok = 0` negative control; the search follows a window past its grid up to a stated limit (issue #104); the normal fit of position and width with confidence intervals and the tail check (`normal_fit`, `t_quantile`, `chi2_quantile`); the draw-set digest (the sampler's device cards as `listing e` prints them) checked across every deck of a draw; the comparison with an earlier record; the campaign, its record and its checks. | The bench's own decks (`reference_job`, `sweep_jobs`), waveform readers (the resolution rule, with its per-draw nominal clock-to-Q, is the mode's own); the seeding path (`runner.compose_deck(seed=)`, `listing e`); `jitter_energy.BenchRun`. |

**SG13G2 specifics the core could not know.** The PDK's `sg13_lv` devices are
subcircuits called with the `X` prefix, and their PSP 103.6 models are
Verilog-A loaded from OSDI shared libraries: an ngspice built without OSDI
cannot simulate this PDK at all. `sg13g2.osdi_prelude` returns a `.control`
block holding only `pre_osdi` lines; ngspice executes `pre_` commands in a
first pass over every control block, before the circuit is parsed, wherever
the block sits in the deck (measured on ngspice-47, 2026-12-15), so the
block the harness places among the model lines loads the models ahead of
the testbench include. `pre_osdi` in `.spiceinit` or `spinit` is rejected
by that ngspice ("no such command available"). `sim/pdk.json` names the
PDK, the model library and the OSDI models; `sim/toolchain.json` pins the
release (`0.3.0`), the ngspice floor (46, the first release that loads the
PDK's OSDI v0.4 models) and the Python floor.

The half-period sampler model assumes independent Gaussian phase increments.
Its min-entropy bound uses the maximum bit-guessing probability over all
prior phases. The derivation is in `entropy.h_from_q`. The grader gives
zero credit when jitter falls below the fixture floor or when the variance
growth across accumulation spans exceeds the configured fit residual.
Passing the fit checks consistency with white jitter. It cannot establish
the physical origin or independence of the noise.

Run the SG13G2 fixture with `python3 -m harness.smoke` from `sim/`
(`--backend local`, its only backend: the three fixture points are small
enough to stay here, and the stage reads each point's waveform). Its
manifest lives in `ro-smoke/deck/` for this dedicated runner. Every
noiseless corner must stay below the jitter floor and fail its entropy
grade. The positive control uses synthetic noise. The same three points as
a fleet run are `runner.run_grid(..., backend="batch")` ("Batch backend").

The fixture records its seed (`sim/ro-smoke/fixture.json`, `seed`). Every
point's deck carries it, the `tt_mismatch` point is run a second time with
it, and the `mismatch_seed_replays` check requires the replay to agree with
the run on period, measurements and draw set -- on every host that has the
PDK, the acceptance evidence that a recorded seed re-derives a mismatch
result. With seed 42 the point measures 319.75 ps on every run (ngspice-47,
IHP-Open-PDK 0.3.0, 2026-12-16). `--json` prints each point's seed and
`draw_set_sha256` beside the replay. `sim/tests/test_seeding.py` makes the
same check hermetically, against the fake PDK.

## The jitter-energy bench (`sim/jitter-energy/`)

The first consumer of the gate measurement behind `ENT-SRC`, `RAW-TAP` and
`RATE` (issue #24, first slice): it measures the jitter-energy constant `a`
and the per-cycle energy `E_cycle` of the candidate starved ring
(`design/starved-ring/`) at the three fixed tuples of the spec and places
them against the DR-0001 planning window. It characterizes and accepts
nothing; no spec row is edited or claimed met.

```
python3 -m harness.jitter_energy                     # recorded run, fleet
python3 -m harness.jitter_energy --no-write          # nothing recorded
python3 -m harness.jitter_energy --backend local     # every deck on this host
python3 -m harness.jitter_energy --tuples nominal --trials 1 --no-write
python3 -m harness.jitter_energy --candidate l050-3s --max-workers 10
python3 -m harness.jitter_energy --candidate l050-3s --max-workers 10 --capacity-wait-s 2700
python3 -m harness.jitter_energy --grid full --candidate l050-3s-ob --max-workers 8 \
    --max-units-per-job 60 --max-concurrent-jobs 4 --job-timeout-s 3480 --timeout-s 600 \
    --capacity-wait-s 2700                           # all 45 points, one record
```

Per tuple it runs three phases, each a `klt sim` deck-list request on the
fleet (two or more decks) or one local `ngspice -b`:

1. **Calibration.** The delay cell stood at its slewing operating point
   (`testbench/cell.sp`: input at a rail, output held at mid-supply by an
   ideal inductor), once per transition direction. `.noise` gives the cell's
   output noise band integral over `[f1, f2]` and `.ac` the band integral of
   its output impedance squared; their ratio is the one-sided current
   density a shunt source at the node needs to reproduce that integral.
   `f1` = 100 MHz sits above the devices' flicker corner, so the target is
   the white part (flicker stays excluded, as the spec states), and the
   record shows the density at each spot frequency and the band's flatness.
2. **Delivered density, on the deck that runs.** A short transient of the
   ring with the sources at the ideal amplitude (`na = sqrt(S / 2 nt)`) is
   read back through the 0 V sense source in series with each source:
   `jitter.delivered_density` turns the recorded current into a density.
   The amplitude is corrected once and checked again after the trials'
   phase: the injected equivalent must reproduce the `.noise` band
   integral within `checks.calibration_tolerance`. The same phase runs the
   ring's two unforced start-up decks (`testbench/ring_startup.sp`: no
   `.ic`, a supply that ramps up from 0 V), noise-free and at the trial
   amplitude. The record states whether the ring started and fails its
   `starts_unforced_with_noise` check when it did not: such a ring needs a
   forced initial condition. The trials keep the `.ic` every earlier record
   used, and their transient runs `startup_s` plus `startup_periods` at the
   unforced period, rounded up to 1 ns (the tuple's `tstop_s` when the
   unforced ring gave none), so a slower or a three-stage cell holds as many
   periods as the committed one.
3. **Trials.** Eight fresh ngspice processes with the sources on and the
   same deck with them off (`na=0`). Each run exports `v(out)`; the rising
   edges at `VDD/2` give `sigma_1` (`entropy.jitter_variance`), the
   random-walk rate, the ring power from the supply current and `E_cycle`;
   the tuple gives `a` with a 95 % Student-t interval across its trials.
   The noise-off control must show no accumulated jitter (a stated fraction
   of the trials' median) or the bench fails.

`--candidate NAME` measures one of the `candidates` in `bench.json` (the
starved-ring re-sizing sweep, issue #67) in place of the committed cell, at
its own stage count, and the record names it. Where a ring's `out` is not a
loop node (an output stage), the forced-start decks of this bench and of the
sampler-aperture bench also set `.ic` on the first cell's output
(`harness/ring_start.py`, read from the netlist); the start-up decks never do.
`--max-workers N` stages a
worker limit on every fleet request: without one the fleet chooses the pool
width, and the first record's ten-deck trial phases ran two-wide.
`--capacity-wait-s N` states how long each fleet launch waits out a capacity
refusal (default 600 s, `klt_request.DEFAULT_CAPACITY_WAIT_S`); the request,
the `--wait-for-capacity` flag and the record's backend line all carry it. A
refusal that outlasts the wait ends the run, and a re-run starts from the
first phase, so under a contended fleet a longer wait keeps a run's earlier
phases from being run again.

**The full analog grid (`--grid full`, issue #153).** The default stays the
three fixed tuples of `bench.json`. `--grid full` runs the same trial count,
per-tuple calibration and checks at all 45 points (`tt`, `ff`, `ss`, `fs`,
`sf` x -40, 25, 125 C x 1.08, 1.20, 1.32 V). The three fixed tuples keep
their names, so the first record's noise-off comparison still applies to
them; the other 42 are named after their coordinates (`fs_-40c_1.08v`) and
have no first-record reference. What differs from the default:

- Each phase (`cal`, `sense-a`, `tran`) covers every tuple in one request,
  so a run is three submissions instead of 135.
- A tuple that cannot be measured (a deck that errors or times out, a ring
  that stalls) leaves the later phases and is recorded as a failed tuple
  with its reason, under a failed `tuple_measured` check; the record's
  status is then `fail`. In the default mode such a tuple still ends the
  run. A phase the fleet returned no report for ends the run in both modes.
- The record opens with the rings each tuple needs for the 8.0 MHz raw
  floor at the measured power of one ring, names the tuple that needs the
  most, says whether it is the spec's expected `mos_ss` / 125 C / 1.08 V,
  and lists the tuples whose own 95 % interval of `a` reaches the same count
  and any tuple that was not measured. A run with `--trials 1` has no
  interval: the record says so and the evidence holds `null`.
- The record sums `elapsed_seconds` once per fleet job ID across all
  attempts, including interrupted phases. If a job reported no time, the
  record gives a lower bound. The runner's clock excludes instance boot
  and any launch a Spot reclaim ended.

`--max-units-per-job N` splits a phase into fleet jobs of at most `N` decks
and `--max-concurrent-jobs K` keeps at most `K` of them in flight.
`klt sim` bounds a job by the sum of its decks' timeouts and refuses a split
job whose bound exceeds the fleet's whole-job ceiling (3600 s);
`--job-timeout-s` states the real bound of a job that runs `--max-workers`
decks side by side.

**Resuming a fleet run.** Pass `--resume WORKSPACE` and the original
campaign options. You can change `--capacity-wait-s`. Before reserving a
record or submitting work, the bench compares the grid, tuple selection,
candidate, trial count, backend, timeouts, worker and job limits, PDK and
bench input hashes with `jitter-campaign.json` in the scratch workspace.
Start a fresh run for `--backend local` or for an older workspace without
that file.

The bench replays complete reports. Before retrying an incomplete phase,
it saves the partial report beside the request as `klt-report-prior-N.json`
and clears the old outputs. The bundle includes these earlier reports.
To rerun only the unfinished decks after a Spot reclaim, save the first
report as `klt-report-prior-1.json` beside the request **before** running
`klt sim <request> --resume` in the phase's own output directory.

A report can name every deck and still be incomplete: `klt` fills a lost
job's place with one entry per deck that never ran. A fresh run stops there,
before it submits a later phase, and a resumed run treats the phase as
incomplete and runs all of it again. A deck that timed out, or whose engine
did not start on a worker that reported back, is graded as a failed deck.

If `klt` recorded a job (`batch-shards*.json`, `batch-receipt*.json`) that no
retained report names, the bench refuses to replay or retry the phase and
leaves the directory as it was, because that job may still be running.
Collect it with `klt sim <request> --resume` first. Jobs the map shows as
never submitted, or as refused for capacity, do not block a retry.

The shards of a split report must match its `shard_count`, name each deck
and each job once, and cover every deck that ran. This holds for fresh,
replayed and earlier reports.

Each unit ID must be unique in its report. The reuse count must agree with
the identified units. Each reused unit must match its originating job's
deck, stimulus, input, stream and output digests. A job that supplied
results and names no PDK counts as an unknown release. Only a job whose
every deck came back without a run is exempt from the pin.

A tuple with an unusable trace (an empty noise export, a sense trace with no
noise, trials with no jitter) is recorded as failed and the other tuples go
on. Both start-up decks must supply a trace with at least two samples at
or after the ramp and reach `startup_tstop_s`. A missing or truncated trace
fails `starts_unforced_with_noise`. A complete noise-free trace with no
crossings records a ring that did not start and leaves that check to the
noisy deck.

The `committed` candidate carries `control`, the first record's account,
stated before the sweep runs: `a` with its 95 % interval, `E_cycle`, the
period and the noise-off `sigma_1` at each tuple; the tolerance the control
must reproduce `E_cycle` and the period within (0.5 %: `trnoise` is
unseeded, so `a` is not held to it and must fall in the recorded interval
instead); and how many times the first record's noise-off level a noise-off
run may show. Every record states its noise-off level against the first
record's and fails `noise_off_at_first_record_level` above it; the control's
record also carries `control_reproduces_first_record` and
`control_a_within_recorded_interval`. A unit test reads the first record's
own table back against the account, so the two cannot drift apart. The
record's planning line gives the ring power of the rings the 8.0 MHz floor
needs at the measured power of one.

The records of the issue #67 sweep each cover one tuple (`--tuples
<name>`), so a cell's three chains ran side by side, three fleet launches
each, instead of one nine-launch run behind a contended fleet. The claim of
such a record names the tuples it ran; its matrix lines state the other
tuples as absent, as for any subset.

The record (`sim/jitter-energy/records/<id>.md`) is written by the core's
`build_record` / `write_record` over the trial grid, so it is append-only
and carries the environment (ngspice build, PDK release, fleet job, git
revision); its Evidence section states the calibration, every trial's deck
hash and jitter statistics, the control, the checks and the planning-window
verdict per tuple. The bundle keeps every deck and log (`units/`), the edge
times of every run and the structured results (`evidence/`) and the design
netlist as run (`design-snapshot.sp`). The bench checks the ngspice version
reported by klt for each batch phase, and checks the PDK release on each
batch worker; a drift in any phase is refused. With
`--allow-toolchain-drift`, the record identifies each phase with a mismatch.
Every backend stages the stimulus under `frozen/`, so each retained deck
includes it by that relative path, and the bundle retains the stimulus files
as executed in `units/frozen/`. From a copy of the bundle's `units/`
directory, replay a native local deck with
`ngspice -b tt-sense-a_25c_1.20v.spice`, with the PDK at the installed path
used by the deck. For a klt run, the bundle also retains each phase's
request and report (`cal-nominal-klt-request.json`,
`tran-nominal-klt-report.json`). The exported waveforms themselves are
not retained (tens of megabytes per run); the edge times are their recorded
form.

The scratch workspace holds one copy of each exported waveform: both
characterization benches read a deck's declared outputs in place. For a
`klt` run that is the file `klt sim` collected, under
`<workspace>/<phase>/klt/klt/<corner-id>/` (each phase stages its decks and
request in `<workspace>/<phase>/klt/` and gives `klt sim` the `klt`
directory beneath it); for a local run it is the deck's own directory,
`<workspace>/<phase>/<corner-id>/`. The outcome's file map names that file. A
requested output that the report does not list as delivered, that the worker
reported missing or that is not on disk is graded `missing output(s): …` on
that deck, an `error` every reader refuses, whether or not a file is there.
(`runner.run_grid` keeps collecting its outputs into `<workspace>/<corner-id>/`.)

**ngspice-47 facts the bench relies on** (measured 2026-12-19):

- `trnoise na nt` breaks the timestep at every `nt` and is smooth in
  between; its low-frequency one-sided density is `2 na² nt` A²/Hz, white
  to about `1/(2 nt)`. Measured on the ring deck: delivered/target
  0.97–1.04 per node before any correction. The series-voltage form is not
  used.
- `.noise` needs an input source with an AC value; after it runs the current
  plot is the integrated noise (`onoise_total`, in volts rms, not V²) and
  the spectrum is one plot back (`setplot noise1`, `onoise_spectrum` in
  V/sqrt(Hz), not V²/Hz). The bench squares the spectrum and integrates it
  itself (trapezoid), and reports ngspice's own integral beside it.
- The `.ac` and `.noise` sweeps of one `dec` line land on slightly different
  frequency grids; the impedance is interpolated log-log onto the noise grid.
- `wrdata` writes a scale column before every vector after the first (a
  complex vector as `scale re im`); the readers in `jitter_energy.py` follow
  that layout. A source inside a subcircuit instance is `v.xr.vsen1` to
  `i(...)`.
- `trnoise` exposes no seed (generator initialised from the process id), so
  no trial can be replayed: the record says so and checks that the trials'
  edge times are distinct. Cross-run independence is unverified.

## The sampler-aperture bench (`sim/sampler-aperture/`)

The companion gate measurement to the jitter-energy bench (issue #31): the
sizing law's second constraint, `T₀ ≥ 2 · A_s · margin`, needs the chosen
sampler cell's paired setup and hold aperture `A_s` against the loaded ring
period. The bench measures both for the candidate cell
(`design/sampler/`) at the three fixed tuples. It characterizes and accepts
nothing; no spec row is edited or claimed met.

```
python3 -m harness.sampler_aperture                     # recorded run, fleet
python3 -m harness.sampler_aperture --no-write          # nothing recorded
python3 -m harness.sampler_aperture --backend local     # every deck on this host
python3 -m harness.sampler_aperture --backend local-parallel  # klt on this host
python3 -m harness.sampler_aperture --tuples nominal --no-write
python3 -m harness.sampler_aperture --ring ../design/starved-ring/candidates/l050-3s.sp
python3 -m harness.sampler_aperture --backend batch --max-workers 2 --ring ../design/starved-ring/candidates/l050-3s-ob.sp
python3 -m harness.sampler_aperture --backend batch --max-workers 2 --capacity-wait-s 2700 --ring ../design/starved-ring/candidates/l050-3s-ob.sp
```

`--ring` names a starved-ring netlist to drive the sampler in place of the
one `bench.json` lists first (issue #67: a re-sizing candidate); the record
names it.

`--max-workers N` stages a worker limit on every klt request, the fleet's
as well as a `local-parallel` one (a `local` run has no pool and is refused
it). State it on a fleet run: a fleet worker resolves its own pool when the
request stages none, and the same ring requests that ran two-wide on
2026-12-24 (at most 14 s per deck, record `20261224-221853-2f74c8c`) ran
eight-wide on 2026-12-28, 127 to 900 s per deck, into the per-deck
timeout: tens of times slower each. The limit rides the retained request
(`units/<phase>-klt-request.json`). `--capacity-wait-s N` is how long each
fleet launch waits out a capacity refusal before the run fails (the
jitter-energy bench's flag, `klt_request`'s 600 s default); the request,
the `--wait-for-capacity` flag and the record's backend line all carry it.

A ring that cannot drive the sampler is recorded, not searched: when the
loaded ring's output does not reach both rails on every edge (the bench's
`min_ring_amplitude`), there is no data edge to sweep a clock against, so
the tuple runs no offset sweep and the record states the loaded period and
swing, a failed `ring_reaches_both_rails`, and `A_s` as not measured. The
ring decks are then the record's grid. A bare ring that does not oscillate
still ends the run without a record.

### Reproducing the committed-ring record

From `sim/` at commit `77350853fec7a0dc85f2b1b585860c210d058d32`,
use the following command with IHP-Open-PDK
0.3.0, OSDI-capable ngspice 47 and klt `0.10.0` to reproduce the procedure
for the committed ring, [record 20261228-161601-d20d7d2](../sampler-aperture/records/20261228-161601-d20d7d2.md)
(it supersedes `20261220-030837-0cbe769`, whose window edges it reproduces).
It appends a new record. The eight retained requests -- the ring decks, the
clock-delay probes, and a coarse and a fine pass per tuple -- specify two
workers, a 900 s per-deck timeout and a 1800 s capacity wait.

```sh
python3 -m harness.sampler_aperture --backend batch --max-workers 2 --timeout-s 900 \
  --capacity-wait-s 1800 --supersedes 20261220-030837-0cbe769
```

The record identifies its checkout as `d20d7d2` (dirty). The commit above
contains the harness and bench manifest from that run. It graded each
direction against a nominal clock-to-Q taken from the setup plateau.
The current harness measures that nominal with a separate settled-data
control at the same PVT and polarity and exports each clock-delay probe
from startup. Re-grading both rings' retained points with the measured
controls reproduced every published endpoint. The measurements and replay
procedure are in [the settled-data control record](../sampler-aperture/records/20261229-010314-af2adc0.md).

Under automatic routing, a multi-deck phase uses a `klt sim` request on
the fleet and a single-deck phase uses local `ngspice -b`. Deck IDs encode
offsets in whole picoseconds, so the fine step must be a positive whole
number of picoseconds. The bench runs these phases.

1. **The ring** (one request for all tuples). The bare five-stage ring, then
   the loaded ring -- the ring with the cell attached and the clock parked --
   once per data direction, and the cell alone at both data levels. The
   loaded decks give the period `T₀` with the cell's load, the loaded output
   slews, the high and low half-periods, the ring edge each direction sweeps
   (the ring's fifth rising or falling edge after start-up), and the power the
   cell draws while its master tracks the ring; the bare deck gives the period
   to compare `T₀` against. The cell-alone decks give its leakage, and later
   its data-pin charge. The loaded decks are also the **reference decks**: the
   same ring and cell without a sampling edge.
2. **The clock-delay probes** (one request for all tuples that can be
   searched; issue #115). One deck per tuple and data direction: a sweep deck
   at offset 0 that exports the cell's data input buffer output `di` from
   startup. The bench counts corresponding pin and inverted buffer crossings
   from their known initial states. An ambiguous cycle leaves both sweeps
   unsearched. Each valid probe shows where the sampling clock (the
   buffered clock `c0`) and a ring edge of that kind (`di`) reach the latch
   against the pins: the clock buffer's delay, the data buffer's, and their
   difference, the **clock delay**, the `t_data - t_clk` at which an edge of
   that kind and the clock reach the latch together.
3. **The coarse pass** (one request per tuple, including the data-pin load
   deck and a settled-data control per swept direction). One deck per offset
   for a rising and for a falling data edge, each over its own limits (`sweep_limits`): the ring's next edge
   falls half a period after the swept one and its previous edge half a
   period before, and a fast ring's half-period is shorter than the sweep, so
   over a fixed extent the latch would meet one of them instead of the swept
   edge. The lower limit aims to keep the next edge's arrival at the latch
   30 ps (`NEXT_EDGE_CLEARANCE_S`) after the clock's; the upper limit aims to
   keep the previous edge's arrival 50 ps
   (`PREVIOUS_EDGE_CLEARANCE_S`) before it. Both are design targets applied
   to an estimate, not verified separations: the arrival delays come from the
   probe at offset 0 and differ by a few picoseconds at the limit itself
   (measured values for `l050-3s-ob` are in
   `design/starved-ring/README.md`). The half-periods are not ring
   averages: they are the distances from the direction's own reference edge
   to the opposite crossings immediately before and after it, so a duty-cycle
   change cannot hide inside a mean. Each limit is the clock delay of the
   other edge kind, less the half-period after the swept edge plus the one
   clearance or plus the half-period before it less the other, snapped inward
   to the coarse grid and kept inside `sweep.lo_s` to `sweep.hi_s` -- the
   most any sweep reaches, so the committed ring's sweeps are unchanged. A
   range under three coarse offsets is recorded as not searched, with the
   numbers that left it so. In every deck the clock pin gets the spec's
   external boundary -- rail to rail, 10-90 % slew 1 ns, the slowest the
   boundary allows -- as one rising edge whose 50 % crossing is `t_clk`; the
   offset is `t_data - t_clk`, each deck's measured 50 % crossings. The
   cell's slave latch starts holding the old bit through `.ic` on its storage
   nodes (the state a previous sampling edge leaves), so no priming pulse is
   needed and the ring's edge is the free-running one. Each deck exports the
   ring node, the clock pin, the buffered clock, the slave storage node, the
   output and the cell's supply current from 0.7 ns before to 3 ns after
   `t_clk`.
4. **The fine pass** (one request per tuple). The coarse pass brackets the
   window on each side with one coarse interval per boundary; the fine pass
   simulates the interior of those intervals at `fine_step_s`.

Every point yields `captured_bit` (which rail the slave storage node ends
on; `None` if it ends between the rails) and `clk_to_q` (the time after
`t_clk` at which that node has entered and stays within 10 % of VDD of its
final rail). `extract_aperture` grades those points against the independently
measured nominal clock-to-Q. A point is *clean* when it captures the new value (setup side) or holds the
old one (hold side) with a clock-to-Q at most twice the nominal clock-to-Q.
A separate control measures that delay for each tuple and toggle direction.
Its data pin is held at the new rail from startup, its slave starts at the
old rail, and it uses the same clock pulse and 50 fF output load as the
sweep. Both the slave and Q must toggle to the new rail after the clock.
Both passes use this one measured delay. A failed control or a sweep
starting with a capture above the delay limit leaves the window unresolved.
The balanced-stream energy is stated only when both directions have plateau
energies. The window lies between the last clean capture and the first clean hold. The loaded Q pin
must also toggle from the old rail and settle at the captured rail, or stay
within 10 % of the old rail throughout a hold. The bench records Q's final
voltage and maximum deviation during a hold. `A_s` is the distance between
the two clean boundaries. The sweep brackets yield an upper and lower
bound, with a zero lower bound when the boundaries share a bracket. The
extractor requires one bracketed window with clean plateaus on both sides
and rejects any unresolved gaps on either plateau. The union of the rising-
and falling-data windows is the
aperture a ring output presents, since it carries both edge directions, and
the record compares the loaded `T₀` with `2 · A_s · margin` at `M` = 1.5.

The sampling energy is the cell's supply charge over the export window less
the same interval of the direction's reference deck: what the sampling edge
alone cost, with a toggle (the output changes) and with a hold. The total
energy per sample adds one sample period of tracking power, which already
includes leakage. Static power is reported separately. The data-pin load
is the charge the data source delivers per full-swing transition when
the cell alone is driven at the loaded ring node's measured edge rates.

**What a noise-free transient can and cannot say.** No `trnoise` source is
in these decks. A real metastable window is as wide as the noise that
decides it; here the outcome flips within a few picoseconds, so the window
measured is the cell's geometric one -- where the data path's delay for a
rising edge and for a falling edge, and the clock phases' hand-over, leave
the outcome dependent on the offset -- and a lower bound on the physical
aperture. The record says so; the ring's jitter at these tuples is in
`sim/jitter-energy/records/`.

**ngspice-47 facts the bench relies on** (measured 2026-12-19):

- `.options interp` writes the solution on the `tran` step grid whatever the
  solver stepped, and its first sample lands one step after `tstart`; the
  bench integrates over the exported range itself.
- The last sample of a vector is `v(n)[length(v(n))-1]`: the `$` index does
  not parse on this build.
- A `.ic` may name a subcircuit's internal node (`v(xs.sa)`) and takes
  `{parameter}` expressions, which is how the slave latch is started
  holding the old bit.
- A node inside a subcircuit instance is `xs.sa` to `v(...)`; a source
  inside one is `i(vvq)`'s own name at the top level.

The record (`sim/sampler-aperture/records/<id>.md`) is written by the core's
`build_record` / `write_record` over the sweep points, so it is append-only
and carries the environment; its Evidence section states the stimulus, the
resolution criterion, the noise caveat, a summary table per tuple, every
window with the points within 60 ps of it, and the checks. The record counts
physical PVT tuples and offset-sweep decks separately. The bundle keeps
every deck and log (`units/`), the structured results
(`evidence/sampler-aperture.json`) and both design netlists as run
(`design-snapshot.sp`). The bench checks the ngspice version reported by klt
for each batch or local-parallel phase, and checks the PDK release on each
batch worker. With `--allow-toolchain-drift`, the record identifies each
phase with a mismatch. All backends retain the stimulus files as executed
in `units/frozen/`. From a copy of the bundle's `units/` directory, replay a native local deck
with `ngspice -b tt-bare_25c_1.20v.spice`, with the PDK at the installed
path used by the deck. For a klt run, the bundle also retains each phase
request and report. Validate a retained request from `units/` with
`klt sim ring-klt-request.json --backend local --dry-run`.
The exported waveforms themselves are not retained.

### The mismatch mode (`--mismatch`, issue #68)

```
python3 -m harness.sampler_aperture --mismatch               # recorded campaign, fleet
python3 -m harness.sampler_aperture --mismatch --draws 200   # the draw count, stated before the run
python3 -m harness.sampler_aperture --mismatch --tuples nominal --no-write
python3 -m harness.sampler_aperture --mismatch --draws 200 --max-units-per-job 300 --max-concurrent-jobs 4
python3 -m harness.sampler_aperture --mismatch --draws 200 --timeout-s 30 --max-units-per-job 100 \
    --max-concurrent-jobs 6 --resume sim/sampler-aperture/_build/bench-<id>   # finish a refused campaign
python3 -m harness.sampler_aperture --mismatch --draws 20 --compare-record 20261224-195437-57690b9   # against an earlier record
```

The nominal bench measures one cell. The mismatch mode measures how the
local mismatch of the sampler's own devices moves its window:
`harness/sampler_mismatch.py` runs, per tuple, a **control search** with
mismatch off (the plain corner; it must land on the windows of the record
`bench.json`'s `mismatch.control_record` names, within the search step), a
**negative control** (the first `control_draws` seeds again with `mm_ok = 0`
on every device, which must show no spread between seeds), `draws`
**seeded draws** under the corner's `mos_*_mismatch` section, seed =
`base_seed` + k for k = 1 .. draws, and a **recorded repeat**: the first
`repeat_draws` seeds drawn a second time, each from a second reference deck
of the same seed and section (its decks under the corner renamed `-r`, so
no deck id collides), which must give its draw's window within the search
step and the same draw-set digest -- the `mm_ok = 0` control cannot show a
seed replaying, since nothing is drawn there. Only the sampler draws: `mm_ok`, the
PDK's per-instance switch, is plumbed through both design netlists as a
subcircuit parameter (default 1, the PDK's own) and the mismatch decks give
the ring `mm_ok = 0`, so the spread the record reports is the sampler's
alone. Each draw owns one reference deck (the loaded ring and the seeded
cell, no sampling edge): it gives the draw its own data edges -- every probe
is placed by them, so each offset is against the draw's own edge -- and its
log carries the seed acknowledgement and the expanded deck. The **draw-set
digest** is the sha256 of the sampler's 28 device cards (`n.xs.*`) as
`listing e` prints them; every deck of a draw must report its reference's
digest, and every seeded reference must show the ring's 20 cards at
`delvto = 0`, `factuo = 1`.

A full offset sweep per draw costs 100 decks (issue #31's record), so the
mode **brackets** instead (`WindowSearch`): round 1 probes a coarse grid
(`coarse_step_s`) reaching `prior_s` beyond each boundary of the control
record's window, and each later round halves the bracket of each edge until
both are `search_step_s` wide. The per-draw nominal clock-to-Q is the
fastest verified new-value capture in the first round that has one, and
the clock-to-Q limit is twice that time. One round is one `klt sim` request for every stream, so
the searches advance together and a campaign needs one submission for the
references, one for the coarse grid and one per widening or halving (each
split into fleet jobs by `--max-units-per-job` when a round would outlive
one job; see "Sizing a campaign" below).

**The search follows the window** (issue #104). The first campaign found 9
of its 120 draw searches with a window beyond the coarse grid, so a search
whose grid holds no clean capture (the setup edge lies below it) or no clean
hold (the hold edge lies above it) no longer ends there: each widening round
extends the grid at the coarse step in that direction, by `prior_s` the
first time and twice as far each round after. Each draw's reference sets
a symmetric limit around the selected data edge. The limit uses the
shorter distance to the preceding or following opposite crossing, less
the measured 10–90 % slew of that kind of edge. The exported time window
can shorten the reach further to leave samples on both sides of the
crossing at its maximum allowed shift. Each probe must contain a crossing
within `checks.max_edge_shift_s` of the reference (5 ps in this bench).

The initial grid is clipped to the allowed range. Widening includes the
last admissible `search_step_s` point, even between coarse-grid points.
A monotone search still missing a plateau there ends `at_limit`. The
record lists the seed, direction, missing edge and last probe. Such a draw
passes `searches_resolved` and has no measured window. A non-monotone
sequence, failed deck or round-cap exit fails that check. Without limits
the grid never widens.

**The fit.** Per tuple and direction, the record fits the measured centres
and widths of resolved draws. With at least two measurements it reports the
mean and sample sigma with model-based 95 % intervals (Student's t for the
mean and chi-square for sigma). For position it reports the largest fitted
|z| and counts beyond two and three fitted sigma. The probability and
expected counts alongside them use independent standard normals with known
parameters. Excess kurtosis describes tail shape. The two-sided Lilliefors
statistic checks overall normality against an approximate 5 % critical
value for samples of at least 20.

A draw at the limit has only an unbracketed edge. The record counts it and
leaves its unknown centre and width out of both fits. The intervals
describe the resolved subset. The full population's spread remains unknown.
For each draw with both windows the bench checks `T_0` / (2 `A_s`) using
that draw's loaded period. The record identifies the smallest ratio, the
number below the sizing margin, and the widest window.

**Against an earlier record.** With `--compare-record ID`, the harness
reads the mismatch evidence under `corners/<id>/` for every selected tuple
before reserving a record or submitting decks. An unreadable bundle or
missing tuple stops the run with a diagnostic. For each tuple, the
`reproduces_<id>_<tuple>` check requires at least one earlier resolved
search among the selected seeds. Each such search must resolve again with
both window edges within one search step and the same draw-set digest.
The record lists changed windows and digests, searches that lost resolution,
and previously attempted searches that now resolve. It counts first-time
searches separately.

The record states the draw count and seeds, the section loaded per tuple,
which devices carry mismatch, the search step, the clock-to-Q rule and the
search limit, the spread of each direction's window width and centre over
the resolved draws with the widest draw, the fit and its tail check, each
recorded repeat beside its draw, the worst draw's union window and the
smallest margin against the sizing law at each draw's own loaded period,
and that it is characterization which does not replace the 1000-draw
campaign the `CORNERS` row requires. The bundle keeps each reference deck
with a trimmed log (the listing's per-instance `.model` cards, which carry
no draw, and its repeated truncation warnings dropped) and each round's
request and report, not the probe decks: every probe's measured values and
digest are in `evidence/sampler-aperture-mismatch.json`, and each report
names every probe deck's sha256.

**Sizing a campaign.** Every round is one `klt sim` request, so the fleet's
whole-job ceiling (`sim`: 3600 s) bounds the decks of one round's job at the
worker pool the job gets; the reference and coarse rounds grow with the draw
count, the halving rounds shrink. `bench.json` states 200 draws per tuple as
the first campaign's count; size what the fleet can finish with `--draws` and
`--tuples`, which the record states either way. To run a round too large for
one job, cap the job (`--max-units-per-job N`, the request's
`batch.max_units_per_job`): `klt sim` cuts each round's deck list into
balanced batch jobs of at most `N` decks and merges their reports into one,
in request order, so the campaign reads a split round exactly as a one-job
round. `--max-concurrent-jobs K` (which needs the cap) keeps at most `K`
shards in flight, each then waiting for fleet capacity on its own. The
record names every shard's job and worker PDK and holds each to the pin; a
round that fits `N` decks stays one job. A slice is admitted only when its
serial bound, `N` decks x `--timeout-s` + 120 s, fits the ceiling, so a cap
of `N` needs `--timeout-s` of at most (3600 - 120) / N; this bench's decks
take under 15 s each on a fleet worker (record `20261220-011200-139b473`),
so `--timeout-s 30 --max-units-per-job 100` is a 2.5 x margin on the
slowest deck.

**Resuming an earlier run.** Every round is one submission, and a
refusal (`batch_no_capacity` after the 600 s wait) ends the run without a
record. `--resume WORKSPACE` finishes such a campaign -- or re-reads a
finished one after a reader fix -- from the scratch
workspace its report named (`scratch workspace:` in the harness output,
`sim/sampler-aperture/_build/bench-<id>/` by default). The resumed run
reuses that workspace, and each phase that left a complete `klt` report
there -- one with an entry for every deck of the phase -- is replayed from
it instead of submitted again, graded exactly as a fresh report is (each
worker's PDK held to the pin). The deck, its stimulus, the two streams and
every output must have the sha256 the report states, and a digest the report
lacks refuses the replay. The decks are staged and the request composed again
in a directory of their own, and the retained request, decks and stimulus
must equal them byte for byte, so another campaign's rounds are never mixed
in: a resumed run repeats the first run's `--draws`, `--tuples`,
`--timeout-s`, job caps, backend and design netlists, and anything else ends
the run before the workspace is changed or a deck submitted. A phase without a complete report (the refused one, or one whose
report lacks a deck or has decks of a lost job) runs again on what the fleet
has then, from a cleared output directory. A job that `klt` recorded and no
report names blocks that, and a split report's shards must cover every deck
that ran (see "Resuming a fleet run" under the jitter-energy bench). The record states the workspace and the phases it
replayed, and a replayed round's dispatch line names the first run's job.
The first run's bundle stays incomplete (diagnostics only) and is not
committed.

## The supply-ripple bench (`sim/supply-ripple/`)

The first bench behind the `INJ` row (issue #105): a ring that locks to a
ripple on its supply stops being random, so the bench asks whether the
committed starved ring locks, and records locked or free at every point. It
characterizes and accepts nothing; no spec row is edited or claimed met, and
no entropy is claimed: a ring that reads free is not thereby random, and a
health test that does not trip on a locked stream is recorded, not hidden.

```
python3 -m harness.supply_ripple --tuples nominal                      # recorded run, fleet
python3 -m harness.supply_ripple --tuples nominal --max-units-per-job 8 --max-concurrent-jobs 8 \
    --max-workers 8 --timeout-s 400 --capacity-wait-s 1800              # sized for ~310 ns decks
python3 -m harness.supply_ripple --tuples nominal --halve-noise on --no-write
python3 -m harness.supply_ripple --tuples nominal --ring ../design/starved-ring/candidates/l050-3s.sp --na 3e-7
```

**Stimulus.** `testbench/ripple.sp`: `Vvdd vddc 0 dc {vdd_val}` is the
ideal supply at the block pin and `Vrip vdd vddc sin(0 {amp} {freq})` the
spec's sinusoidal source in series with it and nothing else, present from
time zero, so the tone's phase at time `t` is `2 pi freq t`. `amp = 0` is
the same ring without ripple. A tone at `f` is named `n:m` for
`f_osc,i = m f / n`: `n` tone cycles per `m` ring periods in one beat (1:1
is `f`, 1:2 is `f/2`, 2:1 is `2f`, 1:5 is `f/5`), at an offset of the
free-running frequency. Every frequency is labelled against the row's band,
10 kHz to 200 MHz: `f`, `f/2` and `2f` of the committed ring lie above it,
and its in-band sub-harmonics start at `f/5` (about 198 MHz).

**Lock criterion** (stated numerically in every record). The rising edges
of the ring output at `VDD/2` in the window, the first `periods` edges after
`settle_s`, are `t_k`. The beat phase of edge `k` against the tone is
`Psi_k = 2 pi m f (t_k - t_0)` wrapped to `(-pi, pi]`, constant under an
`n:m` lock; the period's deterministic intra-beat pattern (each of the `m`
edges of a beat sits at its own tone phase) is removed by taking each
edge's deviation from the circular mean of its class `k mod m`. The ring is
**locked** when the peak deviation over the window is at most a bound, else
**free**: `criterion.quiet_bound_deg` (0.5) for a noise-free deck, whose
only departure from a lock is drift, and `criterion.walk_fraction` (0.4) of
the free ring's expected random-walk spread `360 sigma_1 sqrt(N) / T_0` for
a noise-on deck, from the noise-on control's own `sigma_1` (a free random
walk stays inside 0.4 of its rms spread with probability about 6e-4; a lock
holds its phase). A noise-free deck resolves a detuning of
`Phi_off / (360 N)`; a free ring closer than that to the tone reads locked
in the noise-free deck, whose noise-on twin is then the verdict. The
frequency error (the mean period against the locked period) and the peak and
rms deviation are recorded beside every verdict, and every deck's edge times
are in the bundle (`evidence/edges/`), so a reader recomputes each one.

**The run.** Phase 1 is the no-ripple controls, noise-free (the
free-running period `T_0` the tone grid is built on) and noise-on (the free
ring's `sigma_1`, and the criterion's own negative control: it must read
free). Phase 2 is every tone deck as one `klt sim` request: at the spec's
30 mV each point of `ripple.ratios` runs noise-on (the verdict) and
noise-free (the deterministic control beside it); `ripple.control` is the
large-tone positive control (noise-on, it must lock); `ripple.amplitudes_v`
at `ripple.range_ratios` is the lock range against amplitude, noise-free;
and `ripple.halve` re-runs the 30 mV decks at half `tstep` and `tmax`, `nt`
and `na` unchanged, so every verdict is held to the step (`trnoise` has no
seed: the halved deck is another realization, compared by verdict). The
lock range of a (ratio, amplitude, noise state) is the longest run of
adjacent locked offsets on its grid, open at an end that reaches the grid's
edge. The deck exports `v(out)` on the `tstep` grid (`.options interp`), so
a 310 ns deck is about 4 MB where the jitter bench's is tens.

**Health tests.** One locked and one free case feed
`verification/health_model.py` (RCT and APT at the spec's `C_RCT = 87`,
`C_APT = 828`, window 1024, `f_s` = 8 MHz) with `health.samples` sampled
bits: an ideal sampler reading the ring output high between a rising edge
and the midpoint to the next. One APT window is 128 us and a transient
holds about 310 ns, so the stream is a **stated model built from the
simulated phase**: the free case is white period jitter at the noise-on
control's measured `sigma_1`; the locked case is the locked period's grid
with the deck's measured class offsets and an AR(1) beat-phase residual
fitted to its simulated window; the locked deck's noise-free twin is fed
too, as the spec's balanced periodic control. When no 30 mV noise-on
point locks, a locked deck of the large-tone control group stands in as
the locked case, labelled with its amplitude: a lock at that amplitude,
not at the spec's; when nothing locks, the free case goes alone and the
record says no locked case was available. The record states which of
these it carries, each case's model, sample count, sample rate, cutoffs
and first-trip indices (or none), and the ideal pattern's period (the
denominator of `f_lock / f_s`). Whether the tests trip is a result, not a
check.

**Cost.** The record gives the measured seconds per deck and what the
`INJ` row's sweep would cost at that rate (`sweep`: the geometric points
over the band's decades, the dense sets to order 16 around every in-band
`f_osc/m`, `m f_osc` and `f_s/m`, eight noise-on runs per point), with the
deck length a low tone needs: a deck must span ten tone periods, so below
`10 / tstop` it grows as `10 / f`.

**The ring as a parameter.** `--candidate NAME` takes a netlist of
`bench.json`'s `candidates` table (the jitter-energy bench's) in place of
the committed cell and `--ring PATH` any netlist defining `sro_ring`. The
calibrated noise amplitude (`noise.amplitude_a`, the `amplitude used` of
record `20261219-023203-028e888`) is the committed cell's own, so another
ring needs `--na`, which the record marks unverified.

## Test entry points

All commands from the repository root unless stated. Nothing here needs a
PDK except the analog smoke's SPICE stage.


| Command | Needs | What it covers |
|---|---|---|
| `python3 -m unittest discover -s sim/tests -t sim/tests` | Python only | Estimators, grader, SG13G2 binding (fake PDK tree, injected ngspice), analog smoke's skip / drift / grading paths with synthetic waveforms, the seeding path (deck lines, acknowledgement, draw-set capture, the `run` seed guard and record) against a stand-in simulator, and the `klt sim` batch dispatch — routing, request composition, the portable deck, the submit command line, the fleet report read back, the record's backend block and the CLI's refusal paths — with the one subprocess call patched and an injected submitter (`test_klt_request.py`). The jitter-energy estimators and bench are covered the same way (`test_jitter_energy.py`): densities, the `a` interval, the noise-off control and the DR-0001 planning window against closed-form answers; deck composition, calibration, routing and the record on synthetic data with an injected simulator, fleet and fake PDK; worker drift in any phase, refused or recorded against that phase; and every retained deck's stimulus resolving inside the bundle. The sampler-aperture bench is too (`test_sampler_aperture.py`): a synthetic sampler with a known window, recovered at the sweep grid's resolution and refused when the sweep does not bracket it; the waveform readers against closed-form answers; the per-direction settled-data control and a clipped sweep starting inside the true window; the half-periods, cycle-matched clock-delay probes and each direction's sweep limits against hand-derived values; a fast synthetic ring whose neighbouring edges the fixed extent caught at both ends of the sweep and the derived limits keep out (issue #115); deck composition, the two-pass sweep, routing and the record on synthetic waveforms with an injected simulator, fleet and fake PDK. The supply-ripple bench is too (`test_supply_ripple.py`): the lock criterion, the AR(1) fit, the stream model and the health tests against closed-form answers, and the bench on synthetic waveforms with a known lock truth (an injected simulator and fleet): verdicts follow the truth at every tone, the controls read as the criterion's negative and positive controls, the halved decks keep every verdict, the lock range is bracketed as the truth sets it, the health cases state their model and cutoffs, the locked health case falls back to a labelled large-tone control deck when no 30 mV point locks and a ring that locks nowhere is said so, and the record carries the criterion's numbers. Its mismatch mode is covered the same way (`test_sampler_mismatch.py`): the bracketing search against a monotone truth, the grids it refuses, and the search that follows a window past its grid -- widening upward and downward, the reach doubling each round and stopping at the limit's lattice point, a window past the limit ending at the limit, no widening without limits, the round cap -- the Student's t and chi-square quantiles against the tables, the normal fit on a synthetic sample (intervals that cover the truth, tail counts and kurtosis, two-sided normality rejection, unmeasured draws excluded from the fit), the draw-set digests, the configuration, and the campaign with a window that moves with the seed -- an injected simulator and fleet that answer seeded decks with the acknowledgement and an expanded listing -- including the controls, a draw followed past the grid and one past the limit, a failed probe deck, a probe with another draw set, the comparison with an earlier record and the record's statements, and a round the fleet refuses resumed from the finished rounds' retained reports (only the refused round and the ones after it submitted again; another campaign's workspace refused; a report that lacks a deck not replayed). Tool-gated tests run the real deck against a fake level-1 PDK under the installed ngspice -- among them the same-seed replay of the mismatch point -- and skip, with a reason, without it. |
| `python3 -m unittest discover -s verification/tests -t verification/tests` | Python only | Reference RCT / APT models, cutoff formulas, fixture streams, RTL default parameters, digital smoke's verdict paths. One tool-gated test runs the real cocotb + Icarus bench and skips, with a reason, without them. |
| `python3 -m pytest sim/tests verification/tests` | pytest | The same tests. `verification/conftest.py` keeps pytest out of the cocotb bench directory, which only runs inside a simulator. |
| `cd sim && python3 -m harness.smoke --backend local` | pinned PDK + OSDI-capable ngspice; no `klt` | Analog smoke: estimator self-check, then `ro-smoke` at `tt`, `ss` and `tt_mismatch`, one local `ngspice -b` per point (`--backend local` is the smoke's only backend and the default). `--require-pdk` fails a skip; `--allow-toolchain-drift` runs despite a pin drift; `--json` prints the full report. |
| `python3 verification/smoke.py` | cocotb + Icarus (`iverilog`, `vvp`); no PDK | Digital smoke: compiles `rtl/trng_health_test.v` and runs the cocotb bench against `verification/health_model.py`. `--require-tools` fails a skip; `--json` prints the full report. |

The unittest commands above use each `tests/` directory as its discovery
root. CI discovers packaged suites from their parent directory so unittest
can call the package's `load_tests` hook. The test modules add their source
directories to `sys.path` and use unique basenames so pytest can collect
both trees together.

Exit codes are shared by both smokes: `0` pass or skip, `1` a failed check
or a skipped smoke run with `--require-*`, `2` a malformed fixture. The
analog smoke adds `3` for a toolchain drift it was not allowed to ignore.
A skip always prints `SKIP:` and the reason naming what is absent; a
missing prerequisite is never reported as a pass of the stage it gates.

Skip reasons to expect on a PDK-free unit-test CI: `ngspice not found on
PATH`, `the IHP-Open-PDK sg13g2 install was not located`, `the installed
ngspice has no pre_osdi command` and `PDK ... lacks OSDI model(s)`. CI
installs Icarus Verilog and cocotb 1.9.2 and runs the digital smoke with
`--require-tools`, so the `iverilog` / `vvp` `not found on PATH` and `the
cocotb Python package is not importable` skips are seen only on a host
without them (`verification/README.md`).

## Patterns reused from the sibling canaries

Named in `CLAUDE.md`; read for the split, not vendored.

- `2AMLogic/gf180-trng` -- `design/health_test/rct_apt.py`: the RCT / APT
  cutoff arithmetic (`c_rct`, `c_apt`, the APT degeneracy floor) and the
  model-versus-RTL test split; `sim/harness/bits.py`: SHA-256 counter-mode
  bit sources; `sim/tests/_tool_gate.py` and `sim/selftest.sh
  --require-pdk`: skip with a reason by default, fail under a strict
  switch; `sim/tb/jitter-estimator-calibration`: an analytic anchor for an
  estimator checked on synthetic input.
- `2AMLogic/sky130-trng` -- `digital/model/health.py`: the per-test
  `update()` reference-model shape and the "test the raw tap, never the
  conditioned stream" rule; `digital/tb/cocotb/test_trng_digital_fv.py`:
  the cocotb drive-on-falling-edge / observe-before-drive protocol;
  `sim/bin/bitstream_stats.py`: the SP 800-90B §6.3.1 most-common-value
  estimate; `sim/bin/ro_array_math.py`: the per-ring phase variance `Q`; `sim/ro-ring-jitter-accumulation`: `sigma_k` accumulation
  as the jitter record's form.
- `2AMLogic/sg13g2-pll` -- the `PDK_ROOT`/`PDK` environment convention and
  `.lib <cornerMOShv.lib> <section>` corner sections;
  `2AMLogic/sg13g2-comparator` and `2AMLogic/sg13g2-ldo` (same PDK, same
  scaffold): the four-model OSDI list, `.fetched-version` as the release
  marker, the ngspice floor of 46, and `pre_osdi` first in the control
  block with an unquoted path.

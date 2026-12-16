"""Analog smoke for the sg13g2-trng harness.

BLOCK-SPECIFIC runner on top of the generic core.  Two stages:

1. **Estimator self-check (PDK-free, always runs).**  The jitter-variance
   and min-entropy estimators (:mod:`harness.entropy`) are run over
   deterministic synthetic traces: a white-jitter ring must pass the
   configured checks, and the zero-noise and injection-locked controls must
   fail them.  This is the stage PDK-free CI executes.
2. **SPICE stage (needs the pinned PDK and an OSDI-capable ngspice).**  The
   ``ro-smoke`` deck is composed by the generic core for each fixture point
   -- nominal ``tt``, alternate ``ss``, and ``tt_mismatch`` -- with the
   SG13G2 corner sections and the OSDI prelude bound by
   :mod:`harness.sg13g2`, run one at a time (``num_threads=1``, a shared
   host), and each exported waveform is graded by the estimators.  The deck
   is noiseless on purpose: its jitter must fall BELOW the configured floor
   and its entropy grade must FAIL, which is the "deterministic SPICE is not
   proof of entropy" rule expressed as a check.

Every point's deck carries the fixture's ``seed`` (``runner``'s seeding
path: ``.options seed=<N> seedinfo``, which pins the ``agauss`` draws of the
mismatch corner -- an unseeded ngspice seeds its generator from the process
id, so no two runs draw alike).  The ``tt_mismatch`` point is then run a
second time with the same seed, and the ``mismatch_seed_replays`` check
requires the replay to agree with the run on period, measurements and draw
set: the smoke's own evidence that a recorded seed re-derives a mismatch
result.

When a prerequisite is missing the SPICE stage SKIPS with a reason naming
exactly what is absent (exit 0); a simulator failure or a failed check with
every prerequisite present FAILS (exit 1).  ``--require-pdk`` turns any skip
into a failure for an environment that is supposed to exercise the deck.

The SPICE stage runs on the ``local`` backend -- one ``ngspice -b`` per
fixture point on this host -- and says so (``--backend local``, the only
backend the smoke takes, recorded in its report).  Its three fixture points
are small enough to stay local, and the stage needs the pinned PDK, an
OSDI-capable ngspice and each point's exported waveform right here.  A
multi-point grid meant for the fleet goes through ``runner.run_grid``
(``harness.cli run --backend auto|batch``; :mod:`harness.klt_request`),
not through this smoke.

Reuses, rather than re-derives: the core's manifest loading, deck
composition and seeded ``run_point``; the core's pin preflight
   (:mod:`harness.toolchain`); and the result analysis of a disposable
``--no-write`` run (:func:`harness.report.analyze_results`).  The
skip-or-fail discipline follows gf180-trng's ``sim/selftest.sh
[--require-pdk]``.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import math
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import corners, klt_request, runner, sg13g2
from . import entropy as entropy_mod
from . import pdk as pdk_mod
from . import synthetic as synthetic_mod
from . import testbench as testbench_mod
from . import toolchain as toolchain_mod
from .report import analyze_results
from .strict_json import no_duplicate_keys

SIM_DIR = pdk_mod.SIM_DIR
EXPERIMENT = "ro-smoke"
FIXTURE_FILENAME = "fixture.json"
FIXTURE_KEYS = ("points", "threshold_v", "wave_file", "checks", "seed")
CHECK_KEYS = (
    "jitter_floor_sigma_1_s",
    "t_sample_s",
    "min_h_bound",
    "max_linearity_residual",
    "min_period_ratio_delta",
    "min_mismatch_ratio_delta",
)

EXIT_PASS, EXIT_FAIL, EXIT_USAGE, EXIT_DRIFT = 0, 1, 2, 3

#: The one backend the SPICE stage takes: its fixture points run here.
LOCAL_BACKEND = klt_request.LOCAL

#: The three fixture roles, exactly one point each.
ROLES: tuple[str, ...] = ("nominal", "alternate", "mismatch")

#: Self-check trace parameters: a 320 ps ring jittery enough to pass the
#: fixture floor comfortably, sampled at the fixture sample period.
_SELFCHECK_PERIOD_S = 320e-12
_SELFCHECK_SIGMA_1_S = 2e-12
_SELFCHECK_EDGES = 4000


class FixtureError(ValueError):
    """The smoke fixture is missing or malformed."""


class SmokeSkipped(Exception):
    """The SPICE stage cannot run here; ``reason`` says what is absent."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Fixture:
    points: tuple[dict, ...]
    threshold_v: float
    wave_file: str
    checks: dict[str, float]
    #: The seed every point's deck carries and the mismatch point is replayed
    #: with (see the module docstring).
    seed: int
    source: Path

    @property
    def jitter_limits(self) -> entropy_mod.JitterLimits:
        return entropy_mod.JitterLimits(
            min_sigma_1_s=self.checks["jitter_floor_sigma_1_s"],
            t_sample_s=self.checks["t_sample_s"],
            min_h_bound=self.checks["min_h_bound"],
            max_linearity_residual=self.checks["max_linearity_residual"],
        )


def _positive(value: object, where: str, source: Path) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise FixtureError(
            f"{source}: {where} must be a finite positive number, got {value!r}"
        )
    return float(value)


def load_fixture(path: Path) -> Fixture:
    """Load and validate ``sim/ro-smoke/fixture.json``."""
    path = Path(path)
    try:
        raw = json.loads(path.read_text(), object_pairs_hook=no_duplicate_keys)
    except (OSError, ValueError) as exc:
        raise FixtureError(f"{path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise FixtureError(f"{path}: must be a JSON object")
    unknown = sorted(set(raw) - set(FIXTURE_KEYS) - {"_fixture"})
    if unknown:
        raise FixtureError(f"{path}: unknown fixture field(s) {', '.join(unknown)}")
    missing = [key for key in FIXTURE_KEYS if key not in raw]
    if missing:
        raise FixtureError(f"{path}: missing fixture field(s) {', '.join(missing)}")
    points = raw["points"]
    if not isinstance(points, list) or not points:
        raise FixtureError(f"{path}: 'points' must be a non-empty array")
    roles: dict[str, str] = {}
    checked: list[dict] = []
    for index, point in enumerate(points):
        if not isinstance(point, dict) or set(point) != {
            "corner",
            "temp_c",
            "vdd",
            "role",
        }:
            raise FixtureError(
                f"{path}: points[{index}] must hold exactly corner, temp_c, vdd, role"
            )
        if not isinstance(point["corner"], str) or not point["corner"].strip():
            raise FixtureError(
                f"{path}: points[{index}].corner must be a non-blank string"
            )
        if point["role"] not in ROLES:
            raise FixtureError(
                f"{path}: points[{index}].role must be one of {', '.join(ROLES)}"
            )
        if point["role"] in roles:
            raise FixtureError(f"{path}: two points claim the {point['role']!r} role")
        _positive(point["vdd"], f"points[{index}].vdd", path)
        if (
            isinstance(point["temp_c"], bool)
            or not isinstance(point["temp_c"], (int, float))
            or not math.isfinite(point["temp_c"])
        ):
            raise FixtureError(
                f"{path}: points[{index}].temp_c must be a finite number"
            )
        roles[point["role"]] = point["corner"]
        checked.append(dict(point))
    for role in ROLES:
        if role not in roles:
            raise FixtureError(
                f"{path}: needs one point with the {role!r} role (got {sorted(roles)})"
            )
    checks = raw["checks"]
    if not isinstance(checks, dict) or set(checks) != set(CHECK_KEYS):
        raise FixtureError(
            f"{path}: 'checks' must hold exactly {', '.join(CHECK_KEYS)}"
        )
    limits = {key: _positive(checks[key], f"checks.{key}", path) for key in CHECK_KEYS}
    if not 0.0 < limits["min_h_bound"] <= 1.0:
        raise FixtureError(f"{path}: checks.min_h_bound must lie in (0, 1]")
    try:
        seed = runner.validate_seed(raw["seed"])
    except ValueError as exc:
        raise FixtureError(f"{path}: 'seed': {exc}") from exc
    if seed is None:
        raise FixtureError(
            f"{path}: 'seed' must be an integer from {runner.SEED_MIN} to "
            f"{runner.SEED_MAX}, got {raw['seed']!r}"
        )
    wave_file = raw["wave_file"]
    if (
        not isinstance(wave_file, str)
        or not wave_file.strip()
        or "/" in wave_file
        or wave_file.startswith(".")
    ):
        raise FixtureError(
            f"{path}: 'wave_file' must be a bare file name, got {wave_file!r}"
        )
    return Fixture(
        points=tuple(checked),
        threshold_v=_positive(raw["threshold_v"], "threshold_v", path),
        wave_file=wave_file,
        checks=limits,
        seed=seed,
        source=path,
    )


def estimator_selfcheck(fixture: Fixture) -> list[dict]:
    """Grade three synthetic traces against the fixture's jitter limits.

    Returns one record per trace with ``expected`` and ``observed`` verdicts;
    the self-check passes when they agree for all three.
    """
    limits = fixture.jitter_limits
    traces = (
        (
            "white-jitter ring (positive)",
            "pass",
            synthetic_mod.ring_edges(
                _SELFCHECK_EDGES, _SELFCHECK_PERIOD_S, _SELFCHECK_SIGMA_1_S
            ),
        ),
        (
            "zero-noise ring (negative control)",
            "fail",
            synthetic_mod.ring_edges(_SELFCHECK_EDGES, _SELFCHECK_PERIOD_S),
        ),
        (
            "injection-locked ring (negative control)",
            "fail",
            synthetic_mod.locked_edges(_SELFCHECK_EDGES, 1e-11),
        ),
    )
    out: list[dict] = []
    for name, expected, edges in traces:
        stats = entropy_mod.jitter_variance(edges)
        verdict = entropy_mod.grade_jitter(stats, limits)
        out.append(
            {
                "trace": name,
                "expected": expected,
                "observed": verdict["status"],
                "pass": verdict["status"] == expected,
                "sigma_1_s": stats.sigma_1_fit_s,
                "h_bound": verdict["h_bound"],
            }
        )
    return out


def prerequisites(
    sim_dir: Path,
    *,
    which=shutil.which,
    pdk_finder=sg13g2.find_sg13g2_pdk,
    osdi_support=None,
) -> dict:
    """Resolve everything the SPICE stage needs, or raise :class:`SmokeSkipped`."""
    missing = []
    if not which(runner.NGSPICE):
        missing.append(f"{runner.NGSPICE} not found on PATH")
    try:
        pdk = pdk_finder(sim_dir)
    except pdk_mod.PdkNotFound as exc:
        missing.append(f"the IHP-Open-PDK sg13g2 install was not located: {exc}")
    if missing:
        raise SmokeSkipped("; ".join(missing))
    support = (
        osdi_support() if osdi_support is not None else sg13g2.ngspice_osdi_support()
    )
    problems = sg13g2.osdi_status(pdk, support)
    if problems:
        raise SmokeSkipped("; ".join(problems))
    return {"pdk": pdk, "osdi_support": support}


def _pvt_points(fixture: Fixture) -> list[corners.PvtPoint]:
    out: list[corners.PvtPoint] = []
    for spec in fixture.points:
        corner = corners.resolve_corners([spec["corner"]])[0]
        out.append(
            corners.PvtPoint(
                corner=corner, temp_c=float(spec["temp_c"]), vdd=float(spec["vdd"])
            )
        )
    corners.check_unique_artifact_ids(out)
    return out


def _grade(
    result: runner.PointResult, spec: dict, fixture: Fixture, point_dir: Path
) -> dict:
    """One report row: the point's result, its seed and draw-set digest, and
    the jitter estimate and grade of the waveform it exported into ``point_dir``."""
    row: dict = {
        "corner_id": result.point.corner_id,
        "status": result.status,
        "message": result.message,
        "measurements": result.measurements,
        "role": spec["role"],
        "seed": result.seed,
        "draw_set_sha256": result.draw_set_sha256,
        "draw_set_devices": result.draw_set_devices,
    }
    try:
        stats = entropy_mod.jitter_variance(
            entropy_mod.edge_times_from_wrdata(
                point_dir / fixture.wave_file, fixture.threshold_v
            )
        )
        row["jitter"] = stats.as_dict()
        row["grade"] = entropy_mod.grade_jitter(stats, fixture.jitter_limits)
    except entropy_mod.TraceError as exc:
        row["jitter_error"] = str(exc)
    return row


def run_spice_stage(
    sim_dir: Path,
    fixture: Fixture,
    pdk,
    workdir: Path,
    *,
    run_point=runner.run_point,
) -> tuple[list[dict], list[runner.PointResult], dict | None]:
    """Compose, run and grade every fixture point, one at a time, each with
    the fixture's seed; then run the mismatch point a second time the same way.

    Returns one report row per point beside the core's :class:`PointResult`
    for it, so the core's own analysis can grade the manifest limits, and the
    replay's row (``None`` only for a hand-built fixture without a mismatch
    point). The replay is deliberately not among the results: the requested
    grid is the fixture's points, and :func:`evaluate` judges the replay.
    """
    sg13g2.register_corners()
    tb = testbench_mod.load(Path(sim_dir) / EXPERIMENT / "deck")
    rows: list[dict] = []
    results: list[runner.PointResult] = []
    replay: dict | None = None
    for spec, point in zip(fixture.points, _pvt_points(fixture)):
        point_dir = Path(workdir) / point.corner_id
        result = run_point(
            tb,
            pdk,
            point,
            point_dir,
            num_threads=1,
            extra_subckts=sg13g2.osdi_prelude,
            seed=fixture.seed,
        )
        results.append(result)
        rows.append(_grade(result, spec, fixture, point_dir))
        if spec["role"] == "mismatch" and result.status == "ok":
            # A directory of its own: the replay must not overwrite the
            # waveform and log the graded run is judged on. A failed run is
            # not replayed; the check reports the run's own failure.
            replay_dir = Path(workdir) / "replay" / point.corner_id
            again = run_point(
                tb,
                pdk,
                point,
                replay_dir,
                num_threads=1,
                extra_subckts=sg13g2.osdi_prelude,
                seed=fixture.seed,
            )
            replay = _grade(again, spec, fixture, replay_dir)
    return rows, results, replay


def _replay_check(row: dict, replay: dict | None, seed: int) -> dict:
    """``mismatch_seed_replays``: the mismatch point, run twice with the
    fixture seed, agrees with itself.

    Each comparison is reported in its own words, in the order that makes the
    later ones meaningful: both runs ok, both run with the seed, both with a
    waveform, the same draw set, the same measurements, the same period.
    """
    name = "mismatch_seed_replays"

    def fail(detail: str) -> dict:
        return {"name": name, "pass": False, "detail": detail}

    if row["status"] != "ok":
        return fail(f"the run of the mismatch point is not ok: {row['message']}")
    if replay is None:
        return fail("the mismatch point was not replayed")
    if replay["status"] != "ok":
        return fail(f"the replay of the mismatch point is not ok: {replay['message']}")
    for label, point in (("the run", row), ("the replay", replay)):
        if point.get("seed") != seed:
            return fail(
                f"{label} did not run with the fixture seed {seed} "
                f"(got {point.get('seed')!r})"
            )
        if "jitter" not in point:
            return fail(f"{label} yielded no waveform: {point.get('jitter_error', '')}")
    if not replay["draw_set_sha256"]:
        return fail(
            "no draw set was captured: the expanded deck is missing from the log"
        )
    if replay["draw_set_sha256"] != row["draw_set_sha256"]:
        return fail(
            f"draw set differs between the run and its replay "
            f"({row['draw_set_sha256'][:12]} then {replay['draw_set_sha256'][:12]})"
        )
    if replay["measurements"] != row["measurements"]:
        return fail(
            f"measurements differ: {row['measurements']} then {replay['measurements']}"
        )
    period, again = row["jitter"]["mean_period_s"], replay["jitter"]["mean_period_s"]
    if period != again:
        return fail(
            f"period differs: {period * 1e12:.2f} ps then {again * 1e12:.2f} ps"
        )
    return {
        "name": name,
        "pass": True,
        "detail": (
            f"{row['corner_id']} run twice with seed {seed}: period "
            f"{period * 1e12:.2f} ps both times, measurements and draw set "
            f"({replay['draw_set_devices']} devices, sha256 "
            f"{replay['draw_set_sha256'][:12]}) identical"
        ),
    }


def evaluate(
    fixture: Fixture, rows: list[dict], analysis: dict, replay: dict | None = None
) -> list[dict]:
    """The smoke's checks over the graded points and the seeded replay; each
    carries its evidence."""
    checks: list[dict] = []

    def add(name: str, passed: bool, detail: str) -> None:
        checks.append({"name": name, "pass": bool(passed), "detail": detail})

    failures = [f for f in analysis["failures"]]
    complete = analysis["reconciliation"]["complete"] and analysis["n_ok"] == len(rows)
    add(
        "points_ok",
        complete and not failures,
        f"{analysis['n_ok']}/{len(rows)} points ok, {len(failures)} limit failure(s)",
    )

    by_role = {row["role"]: row for row in rows}
    nominal = by_role["nominal"]
    limits = fixture.checks

    for name, role, key in (
        ("corner_section_effect", "alternate", "min_period_ratio_delta"),
        ("mismatch_include_effect", "mismatch", "min_mismatch_ratio_delta"),
    ):
        other = by_role[role]
        if "jitter" in nominal and "jitter" in other:
            ratio = (
                other["jitter"]["mean_period_s"] / nominal["jitter"]["mean_period_s"]
                - 1.0
            )
            add(
                name,
                abs(ratio) >= limits[key],
                f"|T ratio - 1| = {abs(ratio):.3e} (>= {limits[key]:g})",
            )
        else:
            add(name, False, "no period measured for both points")

    floor = limits["jitter_floor_sigma_1_s"]
    above_or_missing = [
        row["corner_id"]
        for row in rows
        if "jitter" not in row or not row["jitter"]["sigma_1_fit_s"] < floor
    ]
    add(
        "noiseless_below_jitter_floor",
        not above_or_missing,
        f"all points below {floor:g} s"
        if not above_or_missing
        else f"jitter missing or at/above the floor at {', '.join(above_or_missing)}",
    )
    unexpected_grades = [
        row["corner_id"] for row in rows if row.get("grade", {}).get("status") != "fail"
    ]
    add(
        "noiseless_fails_entropy_grade",
        not unexpected_grades,
        "all noiseless points failed the entropy grade"
        if not unexpected_grades
        else f"expected a failing entropy grade at {', '.join(unexpected_grades)}",
    )
    checks.append(_replay_check(by_role["mismatch"], replay, fixture.seed))
    return checks


def run_smoke(
    sim_dir: Path | None = None,
    workdir: Path | None = None,
    *,
    allow_toolchain_drift: bool = False,
    which=shutil.which,
    pdk_finder=sg13g2.find_sg13g2_pdk,
    osdi_support=None,
    run_point=runner.run_point,
    ngspice_version=runner.ngspice_version,
    backend: str = LOCAL_BACKEND,
) -> dict:
    """Run both stages and return the smoke report (see :func:`main` for exit codes)."""
    if backend != LOCAL_BACKEND:
        raise ValueError(
            f"the analog smoke runs its fixture points on the {LOCAL_BACKEND!r} "
            f"backend; --backend {backend!r} is not one it takes (a multi-point "
            "grid goes to the fleet through runner.run_grid)"
        )
    sim_dir = Path(sim_dir or SIM_DIR)
    report: dict = {
        "experiment": EXPERIMENT,
        "status": "fail",
        "exit": EXIT_FAIL,
        "backend": backend,
    }
    fixture = load_fixture(sim_dir / EXPERIMENT / FIXTURE_FILENAME)
    report["fixture"] = str(fixture.source)
    report["seed"] = fixture.seed
    report["seeding"] = runner.seed_convention(fixture.seed)

    selfcheck = estimator_selfcheck(fixture)
    report["estimator_selfcheck"] = selfcheck
    selfcheck_ok = all(item["pass"] for item in selfcheck)

    try:
        pins = toolchain_mod.load_pins(sim_dir)
        pre = prerequisites(
            sim_dir, which=which, pdk_finder=pdk_finder, osdi_support=osdi_support
        )
    except (pdk_mod.PdkConfigError, toolchain_mod.PinsError) as exc:
        report["spice_stage"] = {"status": "error", "reason": str(exc)}
        return report
    except SmokeSkipped as exc:
        report["spice_stage"] = {"status": "skipped", "reason": exc.reason}
        report["status"] = "pass" if selfcheck_ok else "fail"
        report["exit"] = EXIT_PASS if selfcheck_ok else EXIT_FAIL
        return report

    pdk = pre["pdk"]
    report["pdk"] = pdk.provenance()
    report["osdi_support"] = pre["osdi_support"][1]
    try:
        ngspice = ngspice_version()
    except runner.NgspiceMissing as exc:
        report["spice_stage"] = {"status": "error", "reason": str(exc)}
        return report
    report["ngspice"] = ngspice
    drifts = toolchain_mod.check(pdk.version, ngspice, sys.version.split()[0], pins)
    report["toolchain"] = toolchain_mod.summary(
        drifts, pins, allowed=allow_toolchain_drift
    )
    if drifts and not allow_toolchain_drift:
        report["spice_stage"] = {
            "status": "drift",
            "reason": toolchain_mod.format_drifts(drifts),
            "points": [],
            "checks": [],
        }
        report["exit"] = EXIT_DRIFT
        return report

    scratch = _allocate_workspace(workdir or sim_dir / EXPERIMENT / "_selftest")
    report["scratch_workspace"] = str(scratch)
    rows, results, replay = run_spice_stage(
        sim_dir, fixture, pdk, scratch, run_point=run_point
    )
    tb = testbench_mod.load(sim_dir / EXPERIMENT / "deck")
    analysis = analyze_results(tb, [r.point for r in results], results)
    checks = evaluate(fixture, rows, analysis, replay)
    report["spice_stage"] = {
        "status": "pass" if all(c["pass"] for c in checks) else "fail",
        "points": rows,
        "checks": checks,
        "seed": fixture.seed,
        "seeding": report["seeding"],
        "replay": replay,
    }
    ok = selfcheck_ok and all(c["pass"] for c in checks)
    report["status"] = "pass" if ok else "fail"
    report["exit"] = EXIT_PASS if ok else EXIT_FAIL
    return report


def _allocate_workspace(parent: Path) -> Path:
    parent = Path(parent)
    parent.mkdir(parents=True, exist_ok=True)
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return Path(tempfile.mkdtemp(prefix=f"smoke-{stamp}-", dir=parent))


def _draws_text(row: dict) -> str:
    """A point's seed and draw-set digest, for the text report's point line."""
    seed = row.get("seed")
    digest = row.get("draw_set_sha256")
    if seed is None or not digest:
        return "unseeded" if seed is None else f"seed {seed}, no draw set captured"
    return f"seed {seed}, draw set {digest[:12]}"


def format_report(report: dict) -> str:
    lines = [f"== sg13g2-trng analog smoke ({report['experiment']}) =="]
    lines.append(f"backend: {report['backend']} (one ngspice -b per fixture point)")
    selfcheck = report["estimator_selfcheck"]
    verdict = "PASS" if all(i["pass"] for i in selfcheck) else "FAIL"
    lines.append(f"estimator self-check (PDK-free): {verdict}")
    for item in selfcheck:
        lines.append(
            f"  {item['trace']}: expected {item['expected']}, observed {item['observed']}, "
            f"sigma_1 {item['sigma_1_s']:.2e} s, h_bound {item['h_bound']:.3f}"
        )
    stage = report["spice_stage"]
    if stage["status"] == "skipped":
        lines.append(f"SKIP: SPICE stage -- {stage['reason']}")
    elif stage["status"] in ("error", "drift"):
        lines.append(f"{stage['status'].upper()}: SPICE stage -- {stage['reason']}")
    else:
        pdk = report["pdk"]
        lines.append(
            f"PDK: {pdk['variant']} {pdk['version']} via {pdk['discovered_via']} ({pdk['path']})"
        )
        lines.append(f"ngspice: {report['ngspice']} ({report['osdi_support']})")
        lines.append(
            f"seed: {report['seed']} (ngspice {runner.seed_option(report['seed'])} in "
            "every deck; the same deck, seed and ngspice build redraw the same "
            "agauss values)"
        )
        lines.append(f"scratch workspace: {report['scratch_workspace']}")
        for row in stage["points"]:
            jitter = row.get("jitter")
            period = (
                f"{jitter['mean_period_s'] * 1e12:.2f} ps" if jitter else "no waveform"
            )
            sigma = (
                f"sigma_1 {jitter['sigma_1_fit_s']:.2e} s"
                if jitter
                else row.get("jitter_error", "")
            )
            lines.append(
                f"  {row['corner_id']:<22} {row['status']:<6} period {period}, {sigma}"
                f", {_draws_text(row)}"
            )
        for check in stage["checks"]:
            lines.append(
                f"  {'PASS' if check['pass'] else 'FAIL'}  {check['name']}: {check['detail']}"
            )
    lines.append(f"RESULT: {report['status'].upper()}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m harness.smoke",
        description="sg13g2-trng analog smoke: estimator self-check, then the sg13_lv corner/mismatch deck.",
    )
    parser.add_argument(
        "--sim-dir",
        default=None,
        help="simulate a different sim/ tree (default: this one)",
    )
    parser.add_argument(
        "--workdir",
        default=None,
        help="parent for the scratch workspace (default: sim/ro-smoke/_selftest)",
    )
    parser.add_argument(
        "--require-pdk",
        action="store_true",
        help="fail instead of skipping when the PDK, ngspice or OSDI is missing",
    )
    parser.add_argument(
        "--allow-toolchain-drift",
        action="store_true",
        help="run despite a pin drift (reported)",
    )
    parser.add_argument(
        "--json", action="store_true", help="print the full report as JSON"
    )
    parser.add_argument(
        "--backend",
        choices=(LOCAL_BACKEND,),
        default=LOCAL_BACKEND,
        help="where the fixture points run: local (the only backend the smoke "
        "takes; one ngspice -b per point on this host)",
    )
    args = parser.parse_args(argv)
    try:
        report = run_smoke(
            args.sim_dir,
            args.workdir,
            allow_toolchain_drift=args.allow_toolchain_drift,
            backend=args.backend,
        )
    except (FixtureError, FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(format_report(report))
    if args.require_pdk and report["spice_stage"]["status"] == "skipped":
        print(
            f"FAIL (--require-pdk): {report['spice_stage']['reason']}", file=sys.stderr
        )
        return EXIT_FAIL
    return report["exit"]


if __name__ == "__main__":
    sys.exit(main())

"""Unit tests for :mod:`harness.repo_hygiene`, the repo-hygiene checks CI runs.

Run from ``sim/``::

    python3 -m unittest discover -s tests -t .

Standard library only. Each check runs against a temporary directory, so no
expectation depends on the state of the real checkout except the cases that
deliberately read it.
"""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from harness import repo_hygiene

LADDER = (
    "spec",
    "schematic-sim",
    "layout-DRC-LVS-clean",
    "extracted-verified",
    "silicon",
)
MARKER = "<!-- FILL: "
REPO = Path(__file__).resolve().parents[2]


def fence(area: str = "not yet measured", stage: str = "spec") -> str:
    """A README whose whole body is a valid two-line status fence."""
    return f"# block\n\n## Status\n\n```\nArea (measured, post-layout): {area}\nDesign stage: {stage}\n```\n"


def make_tree(files: dict[str, bytes]) -> tempfile.TemporaryDirectory:
    """A temporary directory holding ``files`` (repo-relative path -> bytes)."""
    tmp = tempfile.TemporaryDirectory()
    for rel, data in files.items():
        path = Path(tmp.name) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return tmp


class StatusFenceTest(unittest.TestCase):
    def test_scaffold_fence_is_valid(self):
        self.assertEqual(repo_hygiene.status_fence_problems(fence()), [])

    def test_every_rung_of_the_ladder_is_accepted(self):
        for stage in LADDER:
            with self.subTest(stage=stage):
                self.assertEqual(
                    repo_hygiene.status_fence_problems(fence(stage=stage)), []
                )

    def test_planted_invalid_stage_token_is_caught(self):
        problems = repo_hygiene.status_fence_problems(fence(stage="tapeout"))
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("Design stage:", problems[0])
        self.assertIn("tapeout", problems[0])

    def test_stage_hedge_is_rejected(self):
        for stage in ("spec -> schematic-sim", "spec (aiming at silicon)", "Spec", ""):
            with self.subTest(stage=stage):
                problems = repo_hygiene.status_fence_problems(fence(stage=stage))
                self.assertEqual(len(problems), 1, problems)

    def test_measured_area_with_units_is_accepted(self):
        for area in ("1.059 mm²", "0.04 mm²", "12000 um²", "0 mm²"):
            with self.subTest(area=area):
                self.assertEqual(
                    repo_hygiene.status_fence_problems(fence(area=area)), []
                )

    def test_area_without_units_is_rejected(self):
        problems = repo_hygiene.status_fence_problems(fence(area="1.059"))
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("Area (measured, post-layout):", problems[0])
        self.assertIn("1.059", problems[0])

    def test_area_prose_is_rejected(self):
        for area in (
            "about 1.059 mm²",
            "< 0.04 mm²",
            "TBD",
            "1.059 2.0",
            "Not yet measured",
        ):
            with self.subTest(area=area):
                problems = repo_hygiene.status_fence_problems(fence(area=area))
                self.assertEqual(len(problems), 1, problems)

    def test_missing_fence_is_rejected(self):
        problems = repo_hygiene.status_fence_problems("# block\n\nNothing here.\n")
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("Area (measured, post-layout):", problems[0])

    def test_reversed_fence_is_rejected(self):
        text = "```\nDesign stage: spec\nArea (measured, post-layout): not yet measured\n```\n"
        self.assertEqual(len(repo_hygiene.status_fence_problems(text)), 1)

    def test_separated_fence_is_rejected(self):
        text = fence().replace(
            "Design stage: spec\n", "\nSee below.\n\nDesign stage: spec\n"
        )
        self.assertEqual(len(repo_hygiene.status_fence_problems(text)), 1)

    def test_duplicated_fence_is_rejected(self):
        self.assertEqual(len(repo_hygiene.status_fence_problems(fence() + fence())), 1)

    def test_both_bad_values_are_reported(self):
        problems = repo_hygiene.status_fence_problems(
            "Area (measured, post-layout): 1.059\nDesign stage: tapeout\n"
        )
        self.assertEqual(len(problems), 2, problems)

    def test_indented_mentions_are_not_a_fence(self):
        text = (
            "```\nArea (measured, post-layout): not yet measured\nDesign stage: spec\n```\n\n"
            "     Area (measured, post-layout): the as-built area, as a number\n"
            "     Design stage: exactly one token, from this ladder\n"
        )
        self.assertEqual(repo_hygiene.status_fence_problems(text), [])

    def test_real_readme_passes(self):
        self.assertEqual(
            repo_hygiene.status_fence_problems((REPO / "README.md").read_text()), []
        )


class FillMarkerTest(unittest.TestCase):
    def setUp(self):
        tmp = make_tree(
            {
                "README.md": b"# block\n",
                "layout/toolchain.json": b"{}\n",
                "docs/plan.md": MARKER.encode(),
                ".loom/scripts/x.sh": MARKER.encode(),
                "fixture.md": MARKER.encode(),
                "blob.bin": b"\x00\x01" + MARKER.encode() + b"x\xff\x00",
                "untracked.md": MARKER.encode(),
            }
        )
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.tracked = [
            "README.md",
            "layout/toolchain.json",
            "docs/plan.md",
            ".loom/scripts/x.sh",
            "fixture.md",
        ]

    def test_planted_marker_is_caught(self):
        self.assertEqual(
            repo_hygiene.fill_marker_paths(self.root, ["README.md", "docs/plan.md"]),
            ["docs/plan.md"],
        )

    def test_clean_tree_has_no_hits(self):
        self.assertEqual(
            repo_hygiene.fill_marker_paths(
                self.root, ["README.md", "layout/toolchain.json"]
            ),
            [],
        )

    def test_vendored_paths_are_skipped(self):
        for vendored in (".loom", ".claude", ".codex", ".agents"):
            with self.subTest(vendored=vendored):
                self.assertTrue(repo_hygiene.is_vendored(f"{vendored}/a"))
                self.assertTrue(repo_hygiene.is_vendored(f"{vendored}/deep/file.py"))
        for own in ("loom/a", "sim/.loom/x", "claude.md", ".github/x", "AGENTS.md"):
            with self.subTest(own=own):
                self.assertFalse(repo_hygiene.is_vendored(own))
        self.assertEqual(
            repo_hygiene.fill_marker_paths(self.root, self.tracked),
            ["docs/plan.md", "fixture.md"],
        )

    def test_exempt_paths_are_skipped_on_top_of_the_vendored_ones(self):
        hits = repo_hygiene.fill_marker_paths(
            self.root, self.tracked, exempt=lambda rel: rel == "fixture.md"
        )
        self.assertEqual(hits, ["docs/plan.md"])

    def test_marker_bytes_in_a_binary_file_are_caught(self):
        self.assertEqual(
            repo_hygiene.fill_marker_paths(self.root, ["blob.bin"]), ["blob.bin"]
        )

    def test_untracked_files_are_ignored(self):
        self.assertEqual(repo_hygiene.fill_marker_paths(self.root, ["README.md"]), [])

    def test_missing_tracked_file_is_an_error(self):
        with self.assertRaises(repo_hygiene.HygieneError):
            repo_hygiene.fill_marker_paths(self.root, ["gone.md"])

    def test_problems_name_each_hit(self):
        problems = repo_hygiene.fill_marker_problems(self.root, self.tracked)
        self.assertEqual(len(problems), 2, problems)
        self.assertIn("docs/plan.md", problems[0])
        self.assertTrue(all("FILL" in problem for problem in problems), problems)

    def test_own_source_and_tests_are_exempt(self):
        for own in (
            "sim/harness/repo_hygiene.py",
            "sim/tests/test_repo_hygiene.py",
        ):
            with self.subTest(own=own):
                tmp = make_tree({own: MARKER.encode()})
                try:
                    self.assertEqual(
                        repo_hygiene.fill_marker_problems(Path(tmp.name), [own]), []
                    )
                finally:
                    tmp.cleanup()

    def test_other_files_under_sim_tests_are_not_exempt(self):
        for other in ("sim/tests/test_other.py", "sim/tests/fixtures/x.md"):
            with self.subTest(other=other):
                tmp = make_tree({other: MARKER.encode()})
                try:
                    problems = repo_hygiene.fill_marker_problems(
                        Path(tmp.name), [other]
                    )
                finally:
                    tmp.cleanup()
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(other, problems[0])

    def test_tracked_files_outside_a_git_checkout_is_an_error(self):
        with self.assertRaises(repo_hygiene.HygieneError):
            repo_hygiene.tracked_files(self.root)

    def test_real_tree_is_clean(self):
        tracked = repo_hygiene.tracked_files(REPO)
        self.assertIn("README.md", tracked)
        self.assertNotIn(".loom-managed", tracked)
        self.assertEqual(repo_hygiene.fill_marker_problems(REPO, tracked), [])


class JsonSyntaxTest(unittest.TestCase):
    def test_valid_json_passes(self):
        tmp = make_tree({"a.json": b'{"k": [1, 2]}\n'})
        self.addCleanup(tmp.cleanup)
        self.assertEqual(repo_hygiene.json_problems([Path(tmp.name) / "a.json"]), [])

    def test_syntax_error_is_reported_naming_the_file(self):
        tmp = make_tree({"bad.json": b'{"k": }\n'})
        self.addCleanup(tmp.cleanup)
        problems = repo_hygiene.json_problems([Path(tmp.name) / "bad.json"])
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("bad.json", problems[0])

    def test_duplicate_key_is_reported(self):
        tmp = make_tree({"dup.json": b'{"kind": "analog", "kind": "digital"}\n'})
        self.addCleanup(tmp.cleanup)
        problems = repo_hygiene.json_problems([Path(tmp.name) / "dup.json"])
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("duplicate", problems[0])

    def test_nonstandard_numbers_are_reported(self):
        for literal in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(literal=literal):
                tmp = make_tree({"n.json": f'{{"result": {literal}}}\n'.encode()})
                self.addCleanup(tmp.cleanup)
                problems = repo_hygiene.json_problems([Path(tmp.name) / "n.json"])
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(literal, problems[0])

    def test_missing_file_is_reported(self):
        problems = repo_hygiene.json_problems([Path("/nonexistent/dir/x.json")])
        self.assertEqual(len(problems), 1, problems)

    def test_structurally_invalid_but_syntactically_valid_json_passes(self):
        tmp = make_tree(
            {
                "array-evidence.json": b'{"block": "b", "kind": "analog", "evidence": []}\n'
            }
        )
        self.addCleanup(tmp.cleanup)
        self.assertEqual(
            repo_hygiene.json_problems([Path(tmp.name) / "array-evidence.json"]), []
        )

    def test_paths_cover_the_toolchain_signoff_and_an_optional_flow(self):
        tmp = make_tree(
            {
                "layout/toolchain.json": b"{}",
                "layout/other.json": b"{}",
                "signoff/block-manifest.json": b"{}",
                "signoff/nested/x.json": b"{}",
                "sim/toolchain.json": b"{}",
            }
        )
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.assertEqual(
            repo_hygiene.json_paths(root),
            [root / "layout/toolchain.json", root / "signoff/block-manifest.json"],
        )
        (root / "flow").mkdir()
        (root / "flow/x.json").write_bytes(b"{}")
        self.assertEqual(repo_hygiene.json_paths(root)[-1], root / "flow/x.json")

    def test_real_tree_is_clean(self):
        self.assertEqual(repo_hygiene.json_problems(repo_hygiene.json_paths(REPO)), [])


class RunChecksTest(unittest.TestCase):
    def test_clean_tree_passes(self):
        tmp = make_tree(
            {"README.md": fence().encode(), "layout/toolchain.json": b"{}\n"}
        )
        self.addCleanup(tmp.cleanup)
        self.assertEqual(
            repo_hygiene.run_checks(
                Path(tmp.name), ["README.md", "layout/toolchain.json"]
            ),
            [],
        )

    def test_every_problem_is_reported_once_with_its_path(self):
        tmp = make_tree(
            {
                "README.md": fence(stage="tapeout").encode(),
                "layout/toolchain.json": b"{\n",
                "docs/plan.md": MARKER.encode(),
            }
        )
        self.addCleanup(tmp.cleanup)
        problems = repo_hygiene.run_checks(
            Path(tmp.name), ["README.md", "layout/toolchain.json", "docs/plan.md"]
        )
        self.assertEqual(len(problems), 3, problems)
        for name in ("README.md", "toolchain.json", "docs/plan.md"):
            with self.subTest(name=name):
                self.assertTrue(any(name in problem for problem in problems), problems)

    def test_unreadable_git_index_is_a_problem(self):
        tmp = make_tree(
            {"README.md": fence().encode(), "layout/toolchain.json": b"{}\n"}
        )
        self.addCleanup(tmp.cleanup)
        problems = repo_hygiene.run_checks(Path(tmp.name))
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("git", problems[0])


class CliTest(unittest.TestCase):
    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = repo_hygiene.main(argv)
        return status, out.getvalue(), err.getvalue()

    def test_json_mode_accepts_a_valid_file(self):
        tmp = make_tree({"a.json": b"{}\n"})
        self.addCleanup(tmp.cleanup)
        status, out, err = self.run_cli(["--json", str(Path(tmp.name) / "a.json")])
        self.assertEqual((status, err), (0, ""))
        self.assertIn("a.json", out)

    def test_json_mode_rejects_an_invalid_file(self):
        tmp = make_tree({"a.json": b"{"})
        self.addCleanup(tmp.cleanup)
        status, _, err = self.run_cli(["--json", str(Path(tmp.name) / "a.json")])
        self.assertEqual(status, 1)
        self.assertIn("a.json", err)

    def test_root_option_selects_the_tree(self):
        tmp = make_tree(
            {"README.md": b"# no fence\n", "layout/toolchain.json": b"{}\n"}
        )
        self.addCleanup(tmp.cleanup)
        status, _, err = self.run_cli(["--root", tmp.name])
        self.assertEqual(status, 1)
        self.assertIn("Area (measured, post-layout):", err)

    def test_real_tree_passes(self):
        status, out, err = self.run_cli([])
        self.assertEqual((status, err), (0, ""), err)
        self.assertIn("ok", out)


if __name__ == "__main__":
    unittest.main()

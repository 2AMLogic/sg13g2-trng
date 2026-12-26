"""Exercise the CI unit-test runner on small, isolated suite trees."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


RUNNER = Path(__file__).resolve().parents[2] / ".github/scripts/run_unit_tests.py"
PASSING = """\
import unittest

class Sample(unittest.TestCase):
    def test_passes(self):
        pass
"""


class CiDiscoveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, path, code):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(code)

    def run_ci(self):
        return subprocess.run(
            [sys.executable, RUNNER],
            cwd=self.root,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )

    def test_setup_errors_fail_with_zero_tests_and_a_passing_peer(self):
        self.write("verification/tests/test_peer.py", PASSING)
        module_setup = """
def setUpModule():
    raise RuntimeError('setup failed')
"""
        class_setup = """
    @classmethod
    def setUpClass(cls):
        raise RuntimeError('setup failed')
"""
        for fixture, code in (("setUpModule", module_setup), ("setUpClass", class_setup)):
            with self.subTest(fixture=fixture):
                self.write("sim/tests/test_sample.py", PASSING + code)
                run = self.run_ci()
                self.assertNotEqual(run.returncode, 0, run.stdout)
                self.assertIn(fixture, run.stdout)
                self.assertIn("Ran 0 tests", run.stdout)
                self.assertIn("RuntimeError: setup failed", run.stdout)

    def test_reexported_hook_standalone_and_empty_tree(self):
        self.write("sim/tests/__init__.py", "from .suite import load_tests\n")
        self.write("sim/tests/suite.py", PASSING + """
def load_tests(loader, tests, pattern):
    return loader.loadTestsFromTestCase(Sample)
""")
        self.write("verification/tests/test_peer.py", PASSING)
        (self.root / "views/tests").mkdir(parents=True)
        run = self.run_ci()
        self.assertEqual(run.returncode, 0, run.stdout)
        self.assertIn("ran 2 tests", run.stdout)

    def test_empty_and_missing_trees_fail_the_aggregate_guard(self):
        self.write("sim/tests/__init__.py", "")
        run = self.run_ci()
        self.assertNotEqual(run.returncode, 0, run.stdout)
        self.assertIn("error: no unit tests were discovered", run.stdout)

    def test_early_exit_after_a_passing_tree_fails(self):
        self.write("sim/tests/test_peer.py", PASSING)
        self.write("verification/tests/__init__.py", """
def load_tests(loader, tests, pattern):
    raise SystemExit(0)
""")
        run = self.run_ci()
        self.assertNotEqual(run.returncode, 0, run.stdout)
        self.assertIn("no test count from verification/tests", run.stdout)

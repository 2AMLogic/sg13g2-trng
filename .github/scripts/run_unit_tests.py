"""Run CI's unittest discovery in a fresh interpreter for each suite root."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


def run_suite(count_file: Path) -> int:
    # Match "python -m unittest" run from this suite's working directory.
    sys.path[0] = os.getcwd()
    top = "." if Path("tests/__init__.py").is_file() else "tests"
    # A fixture error can leave testsRun at zero, just like an empty suite.
    result = unittest.main(
        module=None,
        argv=["unittest", "discover", "-s", "tests", "-t", top, "-v"],
        exit=False,
    ).result
    if not result.wasSuccessful():
        return 1
    count_file.write_text(str(result.testsRun))
    return 0


def main() -> int:
    total = 0
    with tempfile.TemporaryDirectory() as tmp:
        for root in ("sim", "verification", "views"):
            if not (Path(root) / "tests").is_dir():
                continue
            print(f"== {root}/tests", flush=True)
            # A separate count per suite lets test output go directly to CI.
            # A hook that exits early cannot reuse a previous suite's count.
            count_file = Path(tmp) / root
            run = subprocess.run([sys.executable, __file__, count_file], cwd=root)
            if run.returncode:
                return run.returncode
            if not count_file.is_file():
                print(f"error: no test count from {root}/tests", file=sys.stderr)
                return 1
            total += int(count_file.read_text())
    if total == 0:
        print("error: no unit tests were discovered", file=sys.stderr)
        return 1
    print(f"ran {total} tests")
    return 0


if __name__ == "__main__":
    sys.exit(run_suite(Path(sys.argv[1])) if len(sys.argv) == 2 else main())

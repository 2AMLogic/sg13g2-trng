"""Keep pytest out of the cocotb bench directory.

``verification/health_test/test_health_test.py`` is a cocotb module: it only
runs inside a simulator (``python3 verification/smoke.py``).  Collected by a
plain ``pytest`` it would either fail to import without cocotb or try to run
cocotb tests without a simulator, so it is ignored here.  The unittest
loader never descends into the directory (it is not a package).
"""

collect_ignore = ["health_test"]

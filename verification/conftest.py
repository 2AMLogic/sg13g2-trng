"""Keep pytest out of the cocotb bench directories.

``verification/health_test/test_health_test.py``,
``verification/conditioner/test_conditioner.py``,
``verification/digital/test_digital.py`` and
``verification/throughput/test_throughput.py`` are cocotb modules: they
only run inside a simulator (``python3 verification/smoke.py`` and
``python3 verification/throughput.py``).  Collected by a plain ``pytest``
they would either fail to import without cocotb or try to run cocotb tests
without a simulator, so they are ignored here.  The unittest loader never
descends into these directories (none is a package).
"""

collect_ignore = ["health_test", "conditioner", "digital", "throughput"]

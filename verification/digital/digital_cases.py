"""Which cases of the digital bench a parameter set can exercise.

Kept apart from ``test_digital.py`` so that the gate-level runner
(``verification/gate_level.py``) and the hermetic tests can ask without
cocotb installed.  The bench imports the constant its raw-tap case is
built on, so the case and the predicate cannot drift apart.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import digital_model as dm  # noqa: E402

#: Healthy re-run samples the raw-tap case feeds before it holds a ring.
TAP_RERUN_HEAD = 4


def inapplicable(n: int, w: int, c_rct: int, c_live) -> dict[str, str]:
    """The cases a parameter set cannot exercise, each with its reason.

    A retrip inside the ``L`` re-run samples needs a ring whose liveness
    cutoff is shorter than the re-run.  With every cutoff equal to ``L`` --
    the in-file default ``C_LIVE = {N{16'd1076}}`` the mapped netlist
    carries -- a ring held from the first re-run sample trips on the last,
    which ``test_retrip_on_the_last_rerun_sample_latches_fault`` covers, and
    the two cases that need the trip earlier cannot be driven.
    """
    length = dm.qualification_length(w, c_rct, c_live)
    reasons = {}
    if min(c_live) >= length:
        reasons["test_block_fault_acceptance_trace"] = (
            f"its retrip lands inside the re-run only on a ring with C_LIVE < L; C_LIVE {tuple(c_live)}, L {length}"
        )
    if min(c_live) + TAP_RERUN_HEAD > length:
        reasons["test_raw_tap_is_never_gated"] = (
            f"it holds a ring from re-run sample {TAP_RERUN_HEAD + 1} and needs the trip before the re-run of "
            f"L = {length} samples passes; the shortest C_LIVE is {min(c_live)}"
        )
    return reasons

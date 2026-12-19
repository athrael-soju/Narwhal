"""Tests for the nvidia-smi output parsers of the GPU inventory.

The parsers read no device file, so unlike the tests of test_accelerators.py these also run on
hosts with a GPU driver.
"""

from __future__ import annotations

import pytest

from narwhal.deployment.launch_engine.accelerators import nvlink_matrix_peers

MATRIX = (
    " \tGPU0\tGPU1\tGPU2\t\n"
    " GPU0\tX\tOK\tNS\t\n"
    " GPU1\tOK\tX\tOK\t\n"
    " GPU2\tNS\tOK\tX\t\n"
    "\nLegend:\n\n  X    = Self\n  OK   = Status Ok\n  NS   = Not supported\n"
)


@pytest.mark.parametrize(
    ("matrix", "peers"),
    [
        (MATRIX, {"0": ["1"], "1": ["0", "2"], "2": ["1"]}),
        ("\x1b[1m\tGPU0\tGPU1\x1b[0m\nGPU0\tX\tOK\nGPU1\tOK\tX\n", {"0": ["1"], "1": ["0"]}),
        (MATRIX.replace(" GPU2\tNS\tOK\tX\t\n", ""), None),
        ("", None),
    ],
    ids=["matrix", "escapes", "missing-row", "empty"],
)
def test_nvlink_matrix_peers_reads_the_ok_marks_of_every_gpu_row(matrix, peers):
    assert nvlink_matrix_peers(matrix) == peers

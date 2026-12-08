# path: tests/integration/test_example.py
import sys

import pytest


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX only")
def test_posix_only():
    pass


@pytest.mark.real_api
def test_selected_explicitly():
    pass

# path: tests/unit/test_example.py
import sys

import pytest

pytestmark = [pytest.mark.asyncio]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals only")
def test_sigterm_drains() -> None:
    assert True


@pytest.mark.xfail(reason="upstream bug, reports when fixed", strict=True)
def test_known_failure() -> None:
    assert False

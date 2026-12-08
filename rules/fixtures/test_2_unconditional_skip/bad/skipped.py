# path: tests/unit/test_example.py
import pytest

pytestmark = [pytest.mark.asyncio, pytest.mark.skip(reason="flaky")]  # expect: TEST-2/unconditional-skip


@pytest.mark.skip(reason="broken since the refactor")  # expect: TEST-2/unconditional-skip
def test_refund() -> None:
    assert True


@pytest.mark.skip  # expect: TEST-2/unconditional-skip
class TestLedger:
    def test_balance(self) -> None:
        assert True

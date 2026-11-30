"""Invalid wake limits must fail before publishing unbounded parent work."""

import pytest

from tests.fixtures.process_settings import configure_process_settings


@pytest.mark.parametrize("name", ["CONVERSATION_WAKE_BUDGET", "INTERIM_WAKE_CONCURRENCY"])
@pytest.mark.parametrize("value", ["bad", "0", "-1", "1.5", " 2", "１２"])
def test_invalid_wake_limit_is_not_replaced_with_a_silent_default(monkeypatch, name, value):
    with pytest.raises(ValueError, match=name):
        configure_process_settings(monkeypatch, **{name: value})

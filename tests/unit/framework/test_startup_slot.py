from __future__ import annotations

import pytest

from agentflow_core.utils.startup_slot import StartupSlot


def test_get_raises_the_slot_message_until_startup_sets_a_value() -> None:
    slot: StartupSlot[str] = StartupSlot(missing="nothing registered")

    with pytest.raises(RuntimeError, match="nothing registered"):
        slot.get()

    slot.set("handler")
    assert slot.get() == "handler"

    slot.set(None)
    with pytest.raises(RuntimeError, match="nothing registered"):
        slot.get()


def test_override_restores_the_registered_value_even_when_the_block_raises() -> None:
    slot: StartupSlot[str] = StartupSlot(missing="nothing registered")
    slot.set("registered")

    with pytest.raises(ValueError), slot.override("fake"):
        assert slot.get() == "fake"
        raise ValueError

    assert slot.get() == "registered"

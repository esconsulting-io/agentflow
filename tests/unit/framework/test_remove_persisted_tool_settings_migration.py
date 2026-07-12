"""Pin removal of the retired persisted chat tool-selection settings."""

from __future__ import annotations

import importlib


def test_remove_persisted_tool_settings_migration_contract() -> None:
    module = importlib.import_module("migrations.versions.0125_remove_persisted_tool_settings")
    executed: list[str] = []
    original_op = module.op
    module.op = type("FakeOp", (), {"execute": staticmethod(executed.append)})()
    try:
        module.upgrade()
        module.downgrade()
    finally:
        module.op = original_op

    assert module.revision == "0125_drop_user_tool_settings"
    assert module.down_revision == "0124_agent_tool_read_authority"
    assert executed == ["UPDATE user_settings SET settings = settings - 'tools' WHERE settings ? 'tools'"]

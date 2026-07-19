from __future__ import annotations

import importlib

from sqlalchemy.dialects.postgresql import JSONB

from framework.database.migration_models import Agent


def test_agent_prompt_chips_migration_and_orm_contract() -> None:
    module = importlib.import_module("migrations.versions.0146_agent_prompt_chips")
    actions: list[tuple[str, str, object]] = []
    original_op = module.op
    module.op = type(
        "FakeOp",
        (),
        {
            "add_column": staticmethod(lambda table, column: actions.append(("add", table, column))),
            "drop_column": staticmethod(lambda table, column: actions.append(("drop", table, column))),
        },
    )()
    try:
        module.upgrade()
        module.downgrade()
    finally:
        module.op = original_op

    assert module.revision == "0146_agent_prompt_chips"
    assert module.down_revision == "0145_knowledge_base_availability"

    add_action, drop_action = actions
    assert add_action[:2] == ("add", "agents")
    column = add_action[2]
    assert column.name == "prompt_chips"
    assert isinstance(column.type, JSONB)
    assert column.nullable is True
    assert drop_action == ("drop", "agents", "prompt_chips")

    assert Agent.__table__.c.prompt_chips.nullable is True
    assert isinstance(Agent.__table__.c.prompt_chips.type, JSONB)

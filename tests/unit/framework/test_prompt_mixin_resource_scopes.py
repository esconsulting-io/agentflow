from __future__ import annotations

from types import SimpleNamespace

import pytest

from framework.agents._prompt_mixin import PromptMixin
from framework.context.tool_context import clear_context, get_artifacts, get_knowledge_bases, get_skills
from framework.evals.context import active_prompt_eval_environment
from framework.execution.runtime_context import RuntimeContext
from framework.models.enums import ExecutionType
from framework.models.executable import ExecutionContext
from framework.models.memory_policy import MemoryPolicy
from framework.prompts.block_registry import prompt_block_registry

pytestmark = pytest.mark.unit


class _PromptHost(PromptMixin):
    def __init__(self) -> None:
        self.name = "MainAgent"
        self.role = ExecutionType.AGENT
        self._db_agent_id = "MainAgent"
        self.config = SimpleNamespace(id=None, voice=None, style=None, verbosity=None)


@pytest.mark.asyncio
async def test_prepare_request_context_binds_resource_scopes_before_dynamic_blocks(monkeypatch):
    seen: dict[str, object] = {}

    async def _build_blocks(*_args, **_kwargs):
        seen["knowledge_bases"] = get_knowledge_bases()
        seen["skills"] = get_skills()
        seen["artifacts"] = get_artifacts()
        seen["eval_environment"] = active_prompt_eval_environment()
        return {}

    clear_context()
    monkeypatch.setattr(prompt_block_registry, "build_blocks", _build_blocks)

    try:
        await _PromptHost()._prepare_request_context(
            RuntimeContext(
                memory_enabled=True,
                knowledge_bases=[],
                skills=["brand"],
                artifacts=[],
                eval_environment="generic",
                memory_policy=MemoryPolicy(),
            ),
            ExecutionContext(call_id="call_1"),
        )
    finally:
        clear_context()

    assert seen == {
        "knowledge_bases": [],
        "skills": ["brand"],
        "artifacts": [],
        "eval_environment": "generic",
    }

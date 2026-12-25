from __future__ import annotations

import pytest

from agentflow_core.agents import _prompt_mixin as prompt_mixin_module
from agentflow_core.context.tool_context import clear_context
from agentflow_core.database.connection import get_current_tenant, set_current_tenant
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.prompts.block_registry import PromptBlockRegistration, PromptBlockRegistry, PromptContext
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture


@pytest.fixture(autouse=True)
def _bind_timezone_tenant():
    clear_context()
    previous_tenant = get_current_tenant()
    set_current_tenant("timezone-tenant")
    yield
    clear_context()
    set_current_tenant(previous_tenant)


async def test_runtime_prompt_context_exposes_timezone_and_scopes_cached_output(monkeypatch: pytest.MonkeyPatch):
    registry = PromptBlockRegistry()
    observed_timezones: list[str | None] = []

    async def _timezone_block(ctx: PromptContext) -> str:
        observed_timezones.append(ctx.user_timezone)
        return ctx.user_timezone or "no timezone"

    registry._register(
        PromptBlockRegistration(
            name="timezone_runtime_probe",
            agents=["TimezoneAgent"],
            builder=_timezone_block,
        )
    )
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="timezone-tenant",
        user_id=canonical_test_user_id("timezone-user"),
    )

    async def _no_shared_redis():
        return None

    monkeypatch.setattr("agentflow_core.utils.redis_pool.get_shared_redis", _no_shared_redis)
    monkeypatch.setattr(prompt_mixin_module, "prompt_block_registry", registry)

    async def build_for_timezone(timezone: str) -> dict[str, str]:
        return await prompt_mixin_module._build_prompt_blocks_for_request(
            "TimezoneAgent",
            names=["timezone_runtime_probe"],
            metadata_overrides={},
            eval_environment=None,
            memory_policy=MemoryPolicy(),
            memory_enabled=True,
            user_timezone=timezone,
        )

    new_york = await build_for_timezone("America/New_York")
    berlin = await build_for_timezone("Europe/Berlin")
    cached_new_york = await build_for_timezone("America/New_York")

    assert "America/New_York" in new_york["timezone_runtime_probe"]
    assert "Europe/Berlin" in berlin["timezone_runtime_probe"]
    assert cached_new_york == new_york
    assert observed_timezones == ["America/New_York", "Europe/Berlin"]


def test_queued_context_cannot_restore_a_previous_core_memory_revision():
    """A delayed job must recapture current withdrawal authority instead of replaying producer state."""
    from agentflow_core.execution.runtime_context import RuntimeContext

    context = RuntimeContext(
        memory_enabled=True,
        core_memory_withdrawal_revision="old-captured-revision",
        system_prompt_configuration_sha256="old-selected-definition",
    )
    assert context.copy().core_memory_withdrawal_revision == "old-captured-revision"
    assert context.copy().system_prompt_configuration_sha256 == "old-selected-definition"
    payload = context.to_payload()
    assert "system_prompt_configuration_sha256" not in payload
    assert RuntimeContext.from_payload(payload).system_prompt_configuration_sha256 is None
    with pytest.raises(ValueError, match="Unexpected runtime context fields: system_prompt_configuration_sha256"):
        RuntimeContext.from_payload({**payload, "system_prompt_configuration_sha256": "old-selected-definition"})
    assert "core_memory_withdrawal_revision" not in payload
    assert RuntimeContext.from_payload(payload).core_memory_withdrawal_revision is None
    with pytest.raises(ValueError, match="Unexpected runtime context fields: core_memory_withdrawal_revision"):
        RuntimeContext.from_payload({**payload, "core_memory_withdrawal_revision": "old-captured-revision"})

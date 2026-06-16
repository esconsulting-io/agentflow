import sys

import pytest

from framework.context.tool_context import clear_context, set_full_context
import framework.prompts  # noqa: F401 — trigger content discovery  # pyright: ignore[reportUnusedImport]
from framework.prompts.block_registry import PromptBlockEmpty, prompt_block_registry

background_delegation_mod = sys.modules["_prompts.background_delegation"]

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _clean_context():  # pyright: ignore[reportUnusedFunction]
    clear_context()
    yield
    clear_context()


async def test_block_is_scoped_to_main_agent():
    reg = prompt_block_registry.get_block("background_delegation")
    assert reg is not None
    assert reg.agents == ["MainAgent"]
    assert reg.builder is not None


async def test_omitted_when_no_tenant_or_user(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")
    with pytest.raises(PromptBlockEmpty):
        await background_delegation_mod.render()


async def test_omitted_when_no_internal_token(monkeypatch):
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    monkeypatch.setattr(
        "framework.services.graphql_client._get_local_api_env_path",
        lambda: None,
    )
    set_full_context(bearer_token=None, tenant_id="t", user_id="u1")
    with pytest.raises(PromptBlockEmpty):
        await background_delegation_mod.render()


async def test_present_when_tenant_user_and_token(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")
    set_full_context(bearer_token=None, tenant_id="t", user_id="u1")
    result = await background_delegation_mod.render()
    assert "blocking by default" in result
    assert "fetch_sub_agent_progress" in result
    assert "message_sub_agent" in result

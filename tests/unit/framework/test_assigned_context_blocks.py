"""User-context blocks are identity-scoped: assigned to agents, never to positions.

The blocks carrying the user's session context (personalization, company
identity, CRM profile, task counts) are configurable dynamic blocks whose
``agents=`` list is the code-agent default assignment. User-created agents
(no code implementation) get every configurable context block by default, so
any of them can power the main chat with zero configuration. An agent's
assigned blocks render wherever it runs — as conversation root or as a
delegated child — because selection depends only on agent identity and its
prompt config.
"""

from __future__ import annotations

import pytest

from framework.models.enums import ExecutionType
import framework.prompts  # noqa: F401 - trigger prompt block discovery
from framework.prompts.block_registry import prompt_block_registry
from framework.prompts.runtime_blocks import configured_dynamic_block_names, get_default_dynamic_block_ids

pytestmark = pytest.mark.unit

_USER_CONTEXT_BLOCKS = ("about_user", "company_context", "crm_context", "tasks_overview")

# Not registered as a code-based agent — a user-created sub-agent is addressed
# purely by name, with no code implementation class.
_USER_SUB_AGENT_NAME = "CustomUserSubAgent"


def _default_names(agent_name: str) -> set[str]:
    return set(get_default_dynamic_block_ids(agent_name))


def test_main_agent_defaults_include_user_context_blocks() -> None:
    names = _default_names("MainAgent")
    for block_name in _USER_CONTEXT_BLOCKS:
        assert block_name in names


def test_user_created_agent_defaults_include_user_context_blocks() -> None:
    """A user-created sub-agent chosen as the chat root needs the user-context
    blocks with zero configuration; defaults cover every configurable block."""
    names = _default_names(_USER_SUB_AGENT_NAME)
    for block_name in _USER_CONTEXT_BLOCKS:
        assert block_name in names


def test_system_worker_defaults_exclude_user_context_blocks() -> None:
    """Code worker sub-agents are not default-assigned the user-context set."""
    names = _default_names("EmailsAgent")
    for block_name in _USER_CONTEXT_BLOCKS:
        assert block_name not in names


def test_domain_agents_default_to_their_domain_blocks() -> None:
    records = _default_names("RecordsAgent")
    assert "crm_context" in records
    assert "tasks_overview" not in records

    tasks = _default_names("TasksAgent")
    assert "tasks_overview" in tasks
    assert "crm_context" not in tasks


def test_crm_field_mappings_stays_pinned_to_records_agent() -> None:
    reg = prompt_block_registry.get_block("crm_field_mappings")
    assert reg is not None
    assert reg.agents == ["RecordsAgent"]
    assert reg.configurable is False
    names = {r.name for r in prompt_block_registry.list("RecordsAgent", block_type="dynamic")}
    assert "crm_field_mappings" in names
    assert "crm_field_mappings" not in {
        r.name for r in prompt_block_registry.list(_USER_SUB_AGENT_NAME, block_type="dynamic")
    }


def test_saved_config_is_authoritative_for_assigned_blocks() -> None:
    """A per-agent prompt config owns the durable selection: deselected
    context blocks drop out, selected ones stay, wherever the agent runs."""
    selected = configured_dynamic_block_names(
        _USER_SUB_AGENT_NAME,
        {"block_ids": ["about_user", "tasks_overview"]},
        role=ExecutionType.AGENT,
    )
    assert selected is not None
    assert "about_user" in selected
    assert "tasks_overview" in selected
    assert "crm_context" not in selected
    assert "company_context" not in selected


def test_selection_has_no_position_inputs() -> None:
    """Block selection is a function of agent identity and config alone — the
    same inputs an execution has at depth 0 and when delegated."""
    no_config = configured_dynamic_block_names(_USER_SUB_AGENT_NAME, None, role=ExecutionType.AGENT)
    assert no_config is None  # registry defaults apply, regardless of position

    empty_selection = configured_dynamic_block_names(
        _USER_SUB_AGENT_NAME,
        {"block_ids": []},
        role=ExecutionType.AGENT,
    )
    assert empty_selection is not None
    for block_name in _USER_CONTEXT_BLOCKS:
        assert block_name not in empty_selection

import pytest

from agents import register_agent_implementations
from framework.agents.agent_factory import AgentFactory
from framework.agents.sub_agent import SubAgent
from framework.bootstrap.tenant_bootstrap import _build_agent_data, _merge_existing_agent_metadata


@pytest.mark.parametrize(("config", "expected_turns"), [({}, 25), ({"max_turns": 10}, 10)])
def test_agent_bootstrap_defaults_turn_limit_and_preserves_explicit_limit(config, expected_turns):
    agent_data = _build_agent_data("TurnBudgetAgent", config)

    assert agent_data["max_turns"] == expected_turns


def test_mainagent_relationship_sync_uses_explicit_parent_agent_metadata():
    register_agent_implementations()
    implementations = AgentFactory.list_implementations()

    child_names = []
    for name, cls in implementations.items():
        if not issubclass(cls, SubAgent):
            continue
        if "MainAgent" not in getattr(cls, "_parent_agent_names", []):
            continue
        agent_data = _build_agent_data(name, cls._agent_config.model_dump())
        child_names.append(agent_data["name"])

    assert {"DefaultSubAgent", "ResearchAgent", "SlackAgent"} <= set(child_names)


def test_agent_bootstrap_persists_capability_flags():
    agent_data = _build_agent_data(
        "CapabilityAgent",
        {
            "description": "test",
            "enable_reflection": True,
        },
    )

    assert agent_data["enable_reflection"] is True
    assert agent_data["voice"] == "default"
    assert agent_data["style"] == "default"
    assert agent_data["verbosity"] == "medium"


def test_agent_bootstrap_persists_response_defaults():
    agent_data = _build_agent_data(
        "StyledAgent",
        {
            "description": "test",
            "voice": "friendly",
            "style": "balanced",
            "verbosity": "low",
        },
    )

    assert agent_data["voice"] == "friendly"
    assert agent_data["style"] == "balanced"
    assert agent_data["verbosity"] == "low"


def test_agent_bootstrap_persists_display_label_metadata():
    agent_data = _build_agent_data(
        "AnalyticsAgent",
        {
            "description": "test",
            "label": "Analytics",
            "icon_color": "blue",
        },
    )

    assert agent_data["metadata"]["label"] == "Analytics"
    assert agent_data["metadata"]["icon_color"] == "blue"


def test_registered_system_agent_decorator_labels_flow_through_bootstrap():
    register_agent_implementations()

    for name, cls in AgentFactory.list_implementations().items():
        config = cls._agent_config
        assert config.label is not None, name

        agent_data = _build_agent_data(name, config.model_dump())

        assert agent_data["metadata"]["label"] == config.label


def test_agent_bootstrap_merges_display_metadata_without_dropping_existing_keys():
    class ExistingAgent:
        metadata = {
            "animation_type": "pulse",
            "label": "Old label",
        }

    agent_data = _build_agent_data(
        "AnalyticsAgent",
        {
            "description": "test",
            "label": "Analytics",
            "icon_color": "blue",
        },
    )

    _merge_existing_agent_metadata(agent_data, ExistingAgent())

    assert agent_data["metadata"] == {
        "animation_type": "pulse",
        "label": "Analytics",
        "icon_color": "blue",
    }


def test_agent_bootstrap_never_overwrites_the_tenant_require_approval_override():
    """A redeploy re-runs bootstrap; the admin's approval choice must survive it.

    ``require_approval`` is tenant-owned for every sub-agent (the decorator is
    only the default), so convergence keeps the stored value even when the
    code-owned metadata carries one.
    """

    class ExistingAgent:
        metadata = {
            "label": "Old label",
            "require_approval": True,
        }

    agent_data = _build_agent_data(
        "AnalyticsAgent",
        {
            "description": "test",
            "label": "Analytics",
        },
    )
    agent_data["metadata"]["require_approval"] = False

    _merge_existing_agent_metadata(agent_data, ExistingAgent())

    assert agent_data["metadata"] == {
        "label": "Analytics",
        "require_approval": True,
    }

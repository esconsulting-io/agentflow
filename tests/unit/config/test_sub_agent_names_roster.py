"""Drift guard for ``config.settings.SUB_AGENT_NAMES``.

``SUB_AGENT_NAMES`` is the scope for the child→parent ``message_parent`` tool
(``tools/internal/background_sub_agents.py``). It must list exactly the
``@sub_agent`` classes that can run as a ``sub_agent_async`` background job,
i.e. those whose ``parents`` include ``MainAgent``. A hidden sub-agent with
``parents=[]`` (``ModelCouncilAgent``) never runs as a background sub-agent, so
scoping ``message_parent`` to it would only ever error. A future roster change
that adds/removes a MainAgent sub-agent must update ``SUB_AGENT_NAMES`` in
lockstep, or this fails loudly.
"""

from config.settings import MAIN_AGENT_NAME, SUB_AGENT_NAMES


def _background_dispatchable_sub_agent_names() -> set[str]:
    from agents import _discover_agent_implementations
    from framework.agents.sub_agent import SubAgent

    names: set[str] = set()
    for cls in _discover_agent_implementations():
        if not issubclass(cls, SubAgent):
            continue
        parents = getattr(cls, "_parent_agent_names", []) or []
        if MAIN_AGENT_NAME in parents:
            names.add(cls._agent_config.name)
    return names


def test_sub_agent_names_matches_registered_main_agent_sub_agents():
    assert set(SUB_AGENT_NAMES) == _background_dispatchable_sub_agent_names()


def test_sub_agent_names_excludes_non_dispatchable_agents():
    # ModelCouncilAgent has parents=[] and is invoked only by the model_council tool.
    assert "ModelCouncilAgent" not in SUB_AGENT_NAMES


def test_sub_agent_names_has_no_duplicates():
    assert len(SUB_AGENT_NAMES) == len(set(SUB_AGENT_NAMES))


def test_default_sub_agent_is_available_to_other_main_agent_sub_agents():
    from agents.default_sub_agent import DefaultSubAgent

    parents = set(getattr(DefaultSubAgent, "_parent_agent_names", []) or [])
    assert set(SUB_AGENT_NAMES) - {"DefaultSubAgent"} <= parents
    assert "DefaultSubAgent" not in parents

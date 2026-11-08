"""Shared database row mappers for agent catalog records."""

from collections.abc import Mapping
from typing import Any, cast

from framework.database.migration_models import Agent as AgentModel
from framework.models.agent_models import TENANT_CONFIGURABLE_LLM_METADATA_KEY, AgentConfig
from framework.personalization import DEFAULT_STYLE, DEFAULT_VERBOSITY, DEFAULT_VOICE


def tenant_configurable_llm_from_metadata(metadata: Mapping[str, Any] | None) -> bool:
    """Read the code-owned system-agent model-edit capability strictly."""
    if metadata is not None and not isinstance(metadata, Mapping):
        raise ValueError("agents.extra_metadata must be an object")
    value = metadata.get(TENANT_CONFIGURABLE_LLM_METADATA_KEY, False) if metadata is not None else False
    if not isinstance(value, bool):
        raise ValueError(f"agents.extra_metadata.{TENANT_CONFIGURABLE_LLM_METADATA_KEY} must be a boolean")
    return value


def agent_model_to_config(db_agent: AgentModel) -> AgentConfig:
    """Convert an ``agents`` ORM row into the public AgentConfig contract."""
    metadata = db_agent.extra_metadata
    if metadata is None:
        metadata = {}
    elif not isinstance(metadata, Mapping):
        raise ValueError("agents.extra_metadata must be an object")
    else:
        metadata = dict(metadata)
    tenant_configurable_llm = tenant_configurable_llm_from_metadata(metadata)
    if tenant_configurable_llm and cast(bool, db_agent.is_system_agent):
        from framework.agents.agent_factory import AgentFactory

        tenant_configurable_llm = AgentFactory.is_sub_agent(cast(str, db_agent.name))
    else:
        tenant_configurable_llm = False
    return AgentConfig(
        id=db_agent.id,
        name=db_agent.name,
        label=metadata.get("label"),
        description=db_agent.description,
        icon=db_agent.icon,
        icon_type=getattr(db_agent, "icon_type", "heroicon"),
        created_by_user_id=db_agent.created_by_user_id,
        is_system_agent=db_agent.is_system_agent,
        sub_agent_count=db_agent.sub_agent_count,
        llm_config=db_agent.llm_config,
        memory_policy=db_agent.memory_policy,
        retrieval_mode=db_agent.retrieval_mode,
        additional_context=db_agent.additional_context,
        max_turns=db_agent.max_turns,
        voice=getattr(db_agent, "voice", None) or DEFAULT_VOICE,
        style=getattr(db_agent, "style", None) or DEFAULT_STYLE,
        verbosity=getattr(db_agent, "verbosity", None) or DEFAULT_VERBOSITY,
        prompt_chips=db_agent.prompt_chips,
        kb_retrieval_options=db_agent.kb_retrieval_options,
        enable_reflection=db_agent.enable_reflection,
        max_reflection_attempts=db_agent.max_reflection_attempts,
        reflection_model=db_agent.reflection_model,
        image_generation_model=db_agent.image_generation_model,
        reflection_criteria=db_agent.reflection_criteria,
        knowledge_bases=None,
        keep_messages=db_agent.keep_messages,
        metadata=metadata,
        tenant_configurable_llm=tenant_configurable_llm,
        icon_color=metadata.get("icon_color"),
        created_at=db_agent.created_at,
        updated_at=db_agent.updated_at,
        is_active=db_agent.is_active,
    )

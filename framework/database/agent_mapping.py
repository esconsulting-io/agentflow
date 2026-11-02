"""Shared database row mappers for agent catalog records."""

from framework.database.migration_models import Agent as AgentModel
from framework.models.agent_models import AgentConfig
from framework.personalization import DEFAULT_STYLE, DEFAULT_VERBOSITY, DEFAULT_VOICE


def agent_model_to_config(db_agent: AgentModel) -> AgentConfig:
    """Convert an ``agents`` ORM row into the public AgentConfig contract."""
    metadata = db_agent.extra_metadata or {}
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
        icon_color=metadata.get("icon_color"),
        created_at=db_agent.created_at,
        updated_at=db_agent.updated_at,
        is_active=db_agent.is_active,
    )

# Export functions from system_prompts for backward compatibility
# API functions for frontend
from .api import (
    build_prompt_preview,
    export_prompt_configuration,
    get_block_details,
    import_prompt_configuration,
    list_prompt_blocks,
    validate_prompt_configuration,
)

# Modular prompt system
from .builder import (
    PromptBuilder,
)
from .builder.registry import (
    get_agent_default_blocks,
    list_all_agents,
)
from .models import (
    CompanyContext,
    ProductContext,
    PromptAssemblyResult,
    PromptBlock,
    PromptBlockCategory,
    PromptBlockMetadata,
    PromptBlockType,
    PromptBuilderConfig,
    PromptContext,
    TaskContext,
    TeamContext,
    UserContext,
)
from .system_prompts import (
    DEFAULT_BASE_SYSTEM_PROMPT,
    DEFAULT_COMBINED_CONTEXT_PROMPT,
    DEFAULT_PLANNING_CONTEXT_PROMPT,
    # Capability execution prompts
    DEFAULT_PLANNING_PROMPT,
    DEFAULT_QUERY_REWRITE_PROMPT,
    DEFAULT_REASONING_CONTEXT_PROMPT,
    DEFAULT_REASONING_PROMPT,
    DEFAULT_REFINEMENT_PROMPT,
    DEFAULT_REFLECTION_CONTEXT_PROMPT,
    # Context integration prompts
    DEFAULT_RETRIEVAL_CONTEXT_PROMPT,
    DEFAULT_SELF_REFLECTION_PROMPT,
    # Base system prompt
    create_system_prompt,
    estimate_attachment_tokens,
    format_context_section,
    format_datetime_section,
    format_documents,
    format_examples,
    # File attachment formatting
    format_file_attachments,
    format_file_documents_for_context,
    format_key_insights,
    # Formatting helper functions
    format_plan_steps,
    format_reasoning_steps,
    format_single_file_attachment,
    format_tools_section,
    # Utility functions
    get_current_time_info,
    get_modular_system_prompt,
    # Compatibility wrappers
    get_system_prompt,
)

# Complete list of exports
__all__ = [
    # System prompt creation
    "create_system_prompt",
    "get_system_prompt",
    "get_modular_system_prompt",
    "DEFAULT_BASE_SYSTEM_PROMPT",
    # Capability execution prompts
    "DEFAULT_PLANNING_PROMPT",
    "DEFAULT_REASONING_PROMPT",
    "DEFAULT_SELF_REFLECTION_PROMPT",
    "DEFAULT_REFINEMENT_PROMPT",
    "DEFAULT_QUERY_REWRITE_PROMPT",
    # Context integration prompts
    "DEFAULT_RETRIEVAL_CONTEXT_PROMPT",
    "DEFAULT_COMBINED_CONTEXT_PROMPT",
    "DEFAULT_PLANNING_CONTEXT_PROMPT",
    "DEFAULT_REASONING_CONTEXT_PROMPT",
    "DEFAULT_REFLECTION_CONTEXT_PROMPT",
    # Formatting helper functions
    "format_plan_steps",
    "format_reasoning_steps",
    "format_key_insights",
    "format_documents",
    "format_file_documents_for_context",
    # File attachment formatting
    "format_file_attachments",
    "format_single_file_attachment",
    "estimate_attachment_tokens",
    # Utility functions
    "get_current_time_info",
    "format_datetime_section",
    "format_examples",
    "format_context_section",
    "format_tools_section",
    # Modular prompt system
    "PromptBuilder",
    "get_agent_default_blocks",
    "list_all_agents",
    # Models
    "PromptBlock",
    "PromptBlockMetadata",
    "PromptBuilderConfig",
    "PromptAssemblyResult",
    "PromptBlockType",
    "PromptBlockCategory",
    "PromptContext",
    "UserContext",
    "TeamContext",
    "ProductContext",
    "CompanyContext",
    "TaskContext",
    "SalesforceOrgContext",
    "SalesforceOperationContext",
    "SalesforceDataContext",
    # API functions
    "list_prompt_blocks",
    "build_prompt_preview",
    "validate_prompt_configuration",
    "export_prompt_configuration",
    "import_prompt_configuration",
    "get_block_details",
]

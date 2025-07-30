# Export functions from system_prompts for backward compatibility
from .system_prompts import (
    # Base system prompt
    get_system_prompt,
    get_modular_system_prompt,
    DEFAULT_BASE_SYSTEM_PROMPT,
    
    # Capability execution prompts  
    DEFAULT_PLANNING_PROMPT,
    DEFAULT_REASONING_PROMPT,
    DEFAULT_SELF_REFLECTION_PROMPT,
    DEFAULT_REFINEMENT_PROMPT,
    DEFAULT_QUERY_REWRITE_PROMPT,
    
    # Context integration prompts
    DEFAULT_RETRIEVAL_CONTEXT_PROMPT,
    DEFAULT_COMBINED_CONTEXT_PROMPT,
    DEFAULT_PLANNING_CONTEXT_PROMPT,
    DEFAULT_REASONING_CONTEXT_PROMPT,
    DEFAULT_REFLECTION_CONTEXT_PROMPT,
    
    # Formatting helper functions
    format_plan_steps,
    format_reasoning_steps,
    format_key_insights,
    format_documents,
    format_file_documents_for_context,
    
    # File attachment formatting
    format_file_attachments,
    format_single_file_attachment,
    estimate_attachment_tokens,
    
    # Utility functions
    get_current_time_info,
    format_datetime_section,
    format_examples,
    format_context_section,
    format_tools_section,
)

# Modular prompt system
from .builder import (
    PromptBuilder,
    AgentRegistry,
    get_agent_defaults
)

from .models import (
    PromptBlock,
    PromptBlockMetadata,
    PromptBuilderConfig,
    PromptAssemblyResult,
    PromptBlockType,
    PromptBlockCategory,
    PromptContext,
    UserContext,
    TeamContext,
    ProductContext,
    CompanyContext,
    TaskContext
)

# API functions for frontend
from .api import (
    list_prompt_blocks,
    get_agent_defaults as api_get_agent_defaults,
    build_prompt_preview,
    validate_prompt_configuration,
    export_prompt_configuration,
    import_prompt_configuration,
    get_block_details
)

# Complete list of exports
__all__ = [
    # Base system prompt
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
    "AgentRegistry", 
    "get_agent_defaults",
    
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
    "api_get_agent_defaults",
    "build_prompt_preview",
    "validate_prompt_configuration",
    "export_prompt_configuration",
    "import_prompt_configuration",
    "get_block_details",
]

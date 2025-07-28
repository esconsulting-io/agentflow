"""
PromptBuilder class for assembling modular prompts.

This class provides a flexible way to build system prompts by combining
modular blocks with dynamic context injection.
"""

import re
from typing import Dict, List, Any, Optional, Union, Callable
from framework.logging.enhanced_logger import get_logger

from ..models.builder_models import (
    PromptBlock, 
    PromptBlockMetadata, 
    PromptBuilderConfig, 
    PromptAssemblyResult,
    PromptBlockType,
    PromptBlockCategory
)
from ..models.prompt_models import PromptContext
from ..blocks import *
from ..blocks.core.background import get_background
from ..blocks.context.datetime import get_datetime_context
from ..blocks.context.examples import get_examples_context
from ..blocks.context.custom import get_custom_context
from ..blocks.capabilities.salesforce_operations import SALESFORCE_OPERATIONS

logger = get_logger()


class PromptBuilder:
    """
    Builder class for assembling system prompts from modular blocks.
    
    Supports:
    - Drag-and-drop UI prompt assembly
    - Object-based context injection
    - XML tag wrapping for frontend parsing
    - Multiple agent configurations
    - Dynamic block registration
    """
    
    def __init__(self, agent_name: str = "default", config: Optional[PromptBuilderConfig] = None):
        """
        Initialize the prompt builder.
        
        Args:
            agent_name: Name of the agent this builder is for
            config: Optional configuration to initialize with
        """
        self.agent_name = agent_name
        self.blocks: Dict[str, PromptBlock] = {}
        self.context_data: Dict[str, PromptContext] = {}
        self.include_datetime = True
        self.include_tools = True
        self.custom_instructions: Optional[str] = None
        
        # Block generators registry
        self._block_generators: Dict[str, Callable] = {}
        
        # Initialize with default blocks if no config provided
        if config:
            self._load_config(config)
        else:
            self._load_default_blocks()
            
        self._register_builtin_generators()

    def _load_config(self, config: PromptBuilderConfig) -> None:
        """Load configuration into the builder."""
        self.agent_name = config.agent_name
        self.context_data = config.context_data
        self.include_datetime = config.include_datetime
        self.include_tools = config.include_tools
        self.custom_instructions = config.custom_instructions
        
        for block in config.blocks:
            self.blocks[block.id] = block

    def _load_default_blocks(self) -> None:
        """Load default blocks for the agent."""
        from .registry import AgentRegistry
        
        # Get agent-specific defaults from registry
        defaults = AgentRegistry.get_defaults(self.agent_name)
        
        # Define all available blocks with their content
        all_blocks = {
            # Core blocks
            "role": ("Role", PromptBlockCategory.CORE, ROLE),
            "background": ("Background", PromptBlockCategory.CORE, BACKGROUND),
            "communication": ("Communication", PromptBlockCategory.CORE, COMMUNICATION),
            "instructions": ("Instructions", PromptBlockCategory.CORE, INSTRUCTIONS),
            "answer_format": ("Answer Format", PromptBlockCategory.CORE, ANSWER_FORMAT),
            
            # Capability blocks
            "ui_formatting": ("UI Formatting", PromptBlockCategory.CAPABILITIES, UI_FORMATTING),
            "salesforce_operations": ("Salesforce Operations", PromptBlockCategory.CAPABILITIES, SALESFORCE_OPERATIONS),
            "data_analysis": ("Data Analysis", PromptBlockCategory.CAPABILITIES, DATA_ANALYSIS_WORKFLOW),
            "tool_guidance": ("Tool Guidance", PromptBlockCategory.CAPABILITIES, TOOL_GUIDANCE),
            "error_handling": ("Error Handling", PromptBlockCategory.CAPABILITIES, ERROR_HANDLING),
        }
        
        # Add only the blocks specified in agent defaults
        for category, block_ids in defaults.items():
            for block_id in block_ids:
                if block_id in all_blocks:
                    name, category_enum, content = all_blocks[block_id]
                    priority = AgentRegistry.get_block_priority(block_id)
                    self.add_block(block_id, name, category_enum, content=content, priority=priority)

    def _register_builtin_generators(self) -> None:
        """Register built-in block generators."""
        self._block_generators.update({
            "get_datetime_context": get_datetime_context,
            "get_examples_context": get_examples_context,
            "get_custom_context": get_custom_context,
            "get_background": get_background,
        })

    def add_block(
        self, 
        block_id: str, 
        name: str, 
        category: PromptBlockCategory,
        content: Optional[str] = None,
        generator: Optional[str] = None,
        description: Optional[str] = None,
        tags: Optional[List[str]] = None,
        priority: int = 0,
        dependencies: Optional[List[str]] = None
    ) -> "PromptBuilder":
        """
        Add a block to the builder.
        
        Args:
            block_id: Unique identifier for the block
            name: Human-readable name
            category: Block category
            content: Static content (for static blocks)
            generator: Generator function name (for dynamic blocks)
            description: Description of the block
            tags: Tags for filtering
            priority: Priority for ordering
            dependencies: Block dependencies
            
        Returns:
            Self for method chaining
        """
        block_type = PromptBlockType.DYNAMIC if generator else PromptBlockType.STATIC
        
        block = PromptBlock(
            id=block_id,
            name=name,
            category=category,
            block_type=block_type,
            content=content,
            generator=generator,
            description=description or f"{name} prompt block",
            tags=tags or [],
            priority=priority,
            dependencies=dependencies or []
        )
        
        self.blocks[block_id] = block
        return self

    def remove_block(self, block_id: str) -> "PromptBuilder":
        """
        Remove a block from the builder.
        
        Args:
            block_id: ID of block to remove
            
        Returns:
            Self for method chaining
        """
        if block_id in self.blocks:
            del self.blocks[block_id]
        return self

    def add_context(self, name: str, context: PromptContext) -> "PromptBuilder":
        """
        Add context data to the builder.
        
        Args:
            name: Name for the context
            context: Context data
            
        Returns:
            Self for method chaining
        """
        self.context_data[name] = context
        return self

    def set_datetime(self, include: bool) -> "PromptBuilder":
        """Set whether to include datetime context."""
        self.include_datetime = include
        return self

    def set_tools(self, include: bool) -> "PromptBuilder":
        """Set whether to include tool information."""
        self.include_tools = include
        return self

    def set_custom_instructions(self, instructions: Optional[str]) -> "PromptBuilder":
        """Set custom instructions."""
        self.custom_instructions = instructions
        return self

    def build(
        self, 
        tool_manager: Optional[Any] = None,
        examples: Optional[List[Dict[str, Any]]] = None,
        additional_context: Optional[Dict[str, Any]] = None
    ) -> PromptAssemblyResult:
        """
        Build the final prompt from all configured blocks.
        
        Args:
            tool_manager: Tool manager for tool information
            examples: Examples to include
            additional_context: Additional context data
            
        Returns:
            PromptAssemblyResult with assembled prompt and metadata
        """
        prompt_parts = []
        blocks_used = []
        
        # Get enabled blocks sorted by priority (higher priority first)
        enabled_blocks = [
            block for block in self.blocks.values() 
            if block.enabled
        ]
        enabled_blocks.sort(key=lambda x: x.priority, reverse=True)
        
        # Process each block
        for block in enabled_blocks:
            try:
                content = self._render_block(block)
                if content:
                    # Wrap content in XML tags with block ID for frontend parsing
                    wrapped_content = f"<{block.id}>\n{content}\n</{block.id}>"
                    prompt_parts.append(wrapped_content)
                    blocks_used.append(block.id)
            except Exception as e:
                logger.warning(f"Failed to render block '{block.id}': {e}")
                continue

        # Add datetime context if enabled
        if self.include_datetime:
            datetime_content = get_datetime_context()
            if datetime_content:
                prompt_parts.append(datetime_content)
                blocks_used.append("datetime_context")

        # Add examples if provided
        if examples:
            examples_content = get_examples_context(examples)
            if examples_content:
                prompt_parts.append(examples_content)
                blocks_used.append("examples_context")

        # Add builder context data if available
        if self.context_data:
            # Convert PromptContext objects to dictionaries
            context_dict = {}
            for name, context in self.context_data.items():
                if hasattr(context, 'dict'):
                    context_dict[name] = context.dict()
                else:
                    context_dict[name] = context
            
            context_content = get_custom_context(context_dict)
            if context_content:
                prompt_parts.append(context_content)
                blocks_used.append("custom_context")
        
        # Add additional context if provided
        if additional_context:
            context_content = get_custom_context(additional_context)
            if context_content:
                prompt_parts.append(context_content)
                blocks_used.append("additional_context")

        # Add custom instructions if provided
        if self.custom_instructions:
            instruction_content = f"\n<custom_instructions>\n{self.custom_instructions}\n</custom_instructions>"
            prompt_parts.append(instruction_content)
            blocks_used.append("custom_instructions")

        # Add tool information if enabled and tool_manager provided
        if self.include_tools and tool_manager:
            try:
                from ..system_prompts import format_tools_section
                tools_definitions = []
                if hasattr(tool_manager, 'list_tools'):
                    tools_definitions = tool_manager.list_tools(format="openai")
                
                tools_content = format_tools_section(tools_definitions, detailed=True)
                if tools_content:
                    prompt_parts.append(f"\n<tools>\n{tools_content}\n</tools>")
                    blocks_used.append("tools")
            except Exception as e:
                logger.warning(f"Failed to add tool information: {e}")

        # Assemble final prompt
        final_prompt = "\n".join(prompt_parts).strip()
        
        # Estimate tokens (rough approximation: 1 token ≈ 4 characters)
        estimated_tokens = len(final_prompt) // 4
        
        return PromptAssemblyResult(
            prompt=final_prompt,
            blocks_used=blocks_used,
            tokens_estimated=estimated_tokens,
            metadata={
                "agent_name": self.agent_name,
                "total_blocks": len(enabled_blocks),
                "context_data_count": len(self.context_data)
            }
        )

    def _render_block(self, block: PromptBlock) -> str:
        """
        Render a single block's content.
        
        Args:
            block: Block to render
            
        Returns:
            Rendered content string
        """
        if block.block_type == PromptBlockType.STATIC:
            return block.content or ""
        
        elif block.block_type == PromptBlockType.DYNAMIC:
            if not block.generator:
                logger.warning(f"Dynamic block '{block.id}' has no generator function")
                return ""
            
            generator = self._block_generators.get(block.generator)
            if not generator:
                logger.warning(f"Generator function '{block.generator}' not found for block '{block.id}'")
                return ""
            
            try:
                # Try to call with context if it accepts it
                import inspect
                sig = inspect.signature(generator)
                if len(sig.parameters) > 0:
                    # Generator expects parameters - provide context data
                    return generator(self.context_data)
                else:
                    # Generator expects no parameters
                    return generator()
            except Exception as e:
                logger.warning(f"Failed to execute generator '{block.generator}': {e}")
                return ""
        
        return ""

    def preview(self, max_length: int = 1000) -> str:
        """
        Get a preview of the assembled prompt.
        
        Args:
            max_length: Maximum length of preview
            
        Returns:
            Preview string
        """
        result = self.build()
        return result.preview(max_length)

    def to_json(self) -> Dict[str, Any]:
        """
        Convert builder configuration to JSON-serializable format.
        
        Returns:
            JSON-serializable dictionary
        """
        return {
            "agent_name": self.agent_name,
            "blocks": [block.dict() for block in self.blocks.values()],
            "context_data": {k: v.dict() for k, v in self.context_data.items()},
            "include_datetime": self.include_datetime,
            "include_tools": self.include_tools,
            "custom_instructions": self.custom_instructions
        }

    def list_blocks(self) -> List[PromptBlockMetadata]:
        """
        List all available blocks with metadata.
        
        Returns:
            List of block metadata
        """
        metadata = []
        for block in self.blocks.values():
            # Generate preview
            preview = ""
            if block.content:
                preview = block.content[:100] + "..." if len(block.content) > 100 else block.content
            elif block.generator:
                preview = f"Dynamic content via {block.generator}()"
            
            # Remove XML tags from preview for cleaner display
            preview = re.sub(r'<[^>]+>', '', preview).strip()
            
            metadata.append(PromptBlockMetadata(
                id=block.id,
                label=block.name,
                description=block.description or f"{block.name} prompt block",
                preview=preview,
                category=block.category,
                block_type=block.block_type,
                tags=block.tags,
                configurable=block.block_type == PromptBlockType.DYNAMIC,
                required_context=[]  # Could be enhanced to detect required context
            ))
        
        return metadata 
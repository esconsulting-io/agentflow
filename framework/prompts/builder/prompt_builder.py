"""
Prompt builder for assembling modular prompts from blocks.

This module provides the core PromptBuilder class for creating modular,
customizable prompts from individual blocks.
"""

import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from ...constants import CHARS_PER_TOKEN_ESTIMATE
from ...logging.enhanced_logger import get_logger

# Import all blocks from the main blocks module
from ..blocks import (
    ANSWER_FORMAT,
    BACKGROUND,
    COMMUNICATION,
    DATA_ANALYSIS_WORKFLOW,
    ERROR_HANDLING,
    INSTRUCTIONS,
    ROLE,
    SALESFORCE_OPERATIONS,
    TOOL_GUIDANCE,
    UI_FORMATTING,
    get_custom_context,
    get_datetime_context,
    get_examples_context,
    get_salesforce_fiscal_quarters_context,
    get_salesforce_mappings_context,
    get_salesforce_rep_hierarchy_context,
    get_salesforce_user_summary_context,
)
from ..models.builder_models import (
    PromptAssemblyResult,
    PromptBlock,
    PromptBlockCategory,
    PromptBlockMetadata,
    PromptBlockType,
    PromptBuilderConfig,
    PromptContext,
)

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

    def __init__(
        self, agent_name: str = "default", config: PromptBuilderConfig | None = None
    ):
        """
        Initialize the prompt builder.

        Args:
            agent_name: Name of the agent this builder is for
            config: Optional configuration to initialize with
        """
        self.agent_name = agent_name
        self.blocks: dict[str, PromptBlock] = {}
        self.context_data: dict[str, PromptContext] = {}
        self.include_datetime = True
        self.include_tools = True
        self.custom_instructions: str | None = None

        # Enhanced prompt builder features
        self.block_overrides: dict[str, dict[str, Any]] = {}
        self.custom_blocks: list[dict[str, Any]] = []
        self.block_order: list[str] | None = None

        # Block generators registry
        self._block_generators: dict[str, Callable] = {}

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
        from .registry import get_agent_default_blocks

        # Get agent-specific defaults from registry
        default_blocks = get_agent_default_blocks(self.agent_name)

        # Define all available blocks with their content
        all_blocks = {
            # Core blocks
            "role": ("Role", PromptBlockCategory.CORE, ROLE),
            "background": ("Background", PromptBlockCategory.CORE, BACKGROUND),
            "communication": ("Communication", PromptBlockCategory.CORE, COMMUNICATION),
            "instructions": ("Instructions", PromptBlockCategory.CORE, INSTRUCTIONS),
            "answer_format": ("Answer Format", PromptBlockCategory.CORE, ANSWER_FORMAT),
            # Capability blocks
            "ui_formatting": (
                "UI Formatting",
                PromptBlockCategory.CAPABILITIES,
                UI_FORMATTING,
            ),
            "salesforce_operations": (
                "Salesforce Operations",
                PromptBlockCategory.CAPABILITIES,
                SALESFORCE_OPERATIONS,
            ),
            "data_analysis": (
                "Data Analysis",
                PromptBlockCategory.CAPABILITIES,
                DATA_ANALYSIS_WORKFLOW,
            ),
            "tool_guidance": (
                "Tool Guidance",
                PromptBlockCategory.CAPABILITIES,
                TOOL_GUIDANCE,
            ),
            "error_handling": (
                "Error Handling",
                PromptBlockCategory.CAPABILITIES,
                ERROR_HANDLING,
            ),
            # Context blocks (dynamic)
            "datetime": ("Datetime", PromptBlockCategory.CONTEXT, None),
            "salesforce_mappings": (
                "Salesforce Mappings",
                PromptBlockCategory.CONTEXT,
                None,
            ),
            "salesforce_user_summary": (
                "Salesforce User Summary",
                PromptBlockCategory.CONTEXT,
                None,
            ),
            "salesforce_fiscal_quarters": (
                "Salesforce Fiscal Quarters",
                PromptBlockCategory.CONTEXT,
                None,
            ),
            "salesforce_rep_hierarchy": (
                "Salesforce Rep Hierarchy",
                PromptBlockCategory.CONTEXT,
                None,
            ),
        }

        # Add blocks in order, validate they exist
        for block_id in default_blocks:
            if block_id in all_blocks:
                name, category_enum, content = all_blocks[block_id]
                if content is None:
                    # Dynamic generator-backed block
                    generator_name = None
                    if block_id == "datetime":
                        generator_name = "get_datetime_context"
                    if block_id == "salesforce_mappings":
                        generator_name = "get_salesforce_mappings_context"
                    elif block_id == "salesforce_user_summary":
                        generator_name = "get_salesforce_user_summary_context"
                    elif block_id == "salesforce_fiscal_quarters":
                        generator_name = "get_salesforce_fiscal_quarters_context"
                    elif block_id == "salesforce_rep_hierarchy":
                        generator_name = "get_salesforce_rep_hierarchy_context"
                    self.add_block(
                        block_id,
                        name,
                        category_enum,
                        generator=generator_name,
                        priority=0,
                    )
                else:
                    self.add_block(
                        block_id, name, category_enum, content=content, priority=0
                    )
            else:
                logger.warning(
                    f"Unknown block '{block_id}' in defaults for agent '{self.agent_name}'"
                )

    def _register_builtin_generators(self) -> None:
        """Register built-in block generators."""
        self._block_generators.update(
            {
                "get_datetime_context": get_datetime_context,
                "get_examples_context": get_examples_context,
                "get_custom_context": get_custom_context,
                "get_salesforce_mappings_context": get_salesforce_mappings_context,
                "get_salesforce_user_summary_context": get_salesforce_user_summary_context,
                "get_salesforce_fiscal_quarters_context": get_salesforce_fiscal_quarters_context,
                "get_salesforce_rep_hierarchy_context": get_salesforce_rep_hierarchy_context,
            }
        )

    def add_block(
        self,
        block_id: str,
        name: str,
        category: PromptBlockCategory,
        content: str | None = None,
        generator: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        priority: int = 0,
        dependencies: list[str] | None = None,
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
            dependencies=dependencies or [],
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

    def set_block_overrides(
        self, overrides: dict[str, dict[str, Any]]
    ) -> "PromptBuilder":
        """Set block content overrides for modified blocks."""
        self.block_overrides = overrides or {}
        return self

    def set_custom_blocks(self, custom_blocks: list[dict[str, Any]]) -> "PromptBuilder":
        """Set custom user-created blocks."""
        self.custom_blocks = custom_blocks or []
        return self

    def set_block_order(self, block_order: list[str]) -> "PromptBuilder":
        """Set explicit block ordering."""
        self.block_order = block_order
        return self

    def set_custom_instructions(self, instructions: str | None) -> "PromptBuilder":
        """Set custom instructions."""
        self.custom_instructions = instructions
        return self

    def build(
        self,
        tool_manager: Any | None = None,
        examples: list[dict[str, Any]] | None = None,
        additional_context: dict[str, Any] | None = None,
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

        # Get enabled blocks
        enabled_blocks = [block for block in self.blocks.values() if block.enabled]

        # Apply custom blocks if provided
        all_blocks = enabled_blocks.copy()
        if self.custom_blocks:
            for custom_block_data in self.custom_blocks:
                # Create a PromptBlock from custom block data
                from ..models.builder_models import (
                    PromptBlock,
                    PromptBlockCategory,
                    PromptBlockType,
                )

                custom_block = PromptBlock(
                    id=custom_block_data.get("id", f"custom_{len(all_blocks)}"),
                    name=custom_block_data.get("name", "Custom Block"),
                    category=PromptBlockCategory.CORE,  # Default category
                    block_type=PromptBlockType.STATIC,
                    content=custom_block_data.get("content", ""),
                    description=custom_block_data.get("description", ""),
                    priority=custom_block_data.get("priority", 0),
                    enabled=True,
                )
                all_blocks.append(custom_block)

        # Apply block ordering if specified, otherwise use priority sorting
        if self.block_order:
            # Create a mapping for quick lookup
            block_map = {block.id: block for block in all_blocks}
            ordered_blocks = []

            # Add blocks in specified order
            for block_id in self.block_order:
                if block_id in block_map:
                    ordered_blocks.append(block_map[block_id])

            # Add any remaining enabled blocks not in the order
            ordered_block_ids = set(self.block_order)
            for block in all_blocks:
                if block.id not in ordered_block_ids:
                    ordered_blocks.append(block)

            all_blocks = ordered_blocks
        else:
            # Keep default order from agent defaults (no priority sorting needed)
            pass

        # Merge builder context and additional context for generators (make available before rendering)
        merged_context = {}
        if self.context_data:
            for name, context in self.context_data.items():
                if hasattr(context, "dict"):
                    merged_context[name] = (
                        context.model_dump()
                        if hasattr(context, "model_dump")
                        else context.dict()
                    )
                else:
                    merged_context[name] = context
        if additional_context and isinstance(additional_context, dict):
            merged_context.update(additional_context)

        # Make merged context available to all generators
        original_context = self.context_data.copy()
        self.context_data.update(merged_context)

        # Process each block
        for block in all_blocks:
            try:
                content = self._render_block(block)
                if content:
                    # Only wrap content if it doesn't already have XML tags
                    content_stripped = content.strip()
                    if content_stripped.startswith(
                        f"<{block.id}>"
                    ) and content_stripped.endswith(f"</{block.id}>"):
                        # Content already has proper XML tags, use as-is
                        prompt_parts.append(content)
                    else:
                        # Wrap content in XML tags with block ID for frontend parsing
                        wrapped_content = f"<{block.id}>\n{content}\n</{block.id}>"
                        prompt_parts.append(wrapped_content)
                    blocks_used.append(block.id)
            except Exception as e:
                logger.warning(f"Failed to render block '{block.id}': {e}")
                continue

        # Skip built-in datetime - handled via 'datetime' block in selected_blocks

        # Add examples if provided
        if examples:
            examples_content = get_examples_context(examples)
            if examples_content:
                prompt_parts.append(examples_content)
                blocks_used.append("examples_context")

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
                if hasattr(tool_manager, "list_tools"):
                    tools_definitions = tool_manager.list_tools(format="openai")

                tools_content = format_tools_section(tools_definitions, detailed=True)
                if tools_content:
                    prompt_parts.append(f"\n<tools>\n{tools_content}\n</tools>")
                    blocks_used.append("tools")
            except Exception as e:
                logger.warning(f"Failed to add tool information: {e}")

        # Restore original context
        self.context_data = original_context

        # Assemble final prompt with proper spacing between sections
        final_prompt = "\n\n".join(prompt_parts).strip()

        # Estimate tokens (rough approximation: 1 token ≈ average characters per token)
        estimated_tokens = len(final_prompt) // CHARS_PER_TOKEN_ESTIMATE

        return PromptAssemblyResult(
            prompt=final_prompt,
            blocks_used=blocks_used,
            tokens_estimated=estimated_tokens,
            metadata={
                "agent_name": self.agent_name,
                "total_blocks": len(enabled_blocks),
                "context_data_count": len(merged_context),
                "dynamic_sections": self._get_dynamic_sections_info(
                    blocks_used, tool_manager
                ),
                "static_sections": self._get_static_sections_info(blocks_used),
                "build_timestamp": datetime.now().isoformat(),
            },
        )

    def _get_dynamic_sections_info(
        self, blocks_used: list[str], tool_manager: Any = None
    ) -> dict[str, Any]:
        """Get information about dynamic sections that were included in the prompt."""
        dynamic_info = {}

        # Check for dynamic blocks
        for block_id in blocks_used:
            if block_id in self.blocks:
                block = self.blocks[block_id]
                if block.block_type == PromptBlockType.DYNAMIC or block.generator:
                    dynamic_info[block_id] = {
                        "type": "generator_block",
                        "generator": block.generator,
                        "description": (
                            f"Dynamic content via {block.generator}()"
                            if block.generator
                            else "Dynamic block"
                        ),
                    }

        # Check for built-in dynamic sections
        if "datetime_context" in blocks_used or self.include_datetime:
            dynamic_info["datetime_context"] = {
                "type": "built_in_dynamic",
                "description": "Current date and time information",
                "updates": "every_build",
            }

        if "tools" in blocks_used or (self.include_tools and tool_manager):
            tool_count = 0
            if tool_manager and hasattr(tool_manager, "list_tools"):
                try:
                    tools = tool_manager.list_tools(format="openai")
                    tool_count = len(tools) if tools else 0
                except Exception:
                    pass

            dynamic_info["tools"] = {
                "type": "built_in_dynamic",
                "description": f"Available tools and their definitions ({tool_count} tools)",
                "updates": "when_tools_change",
            }

        if "custom_instructions" in blocks_used:
            dynamic_info["custom_instructions"] = {
                "type": "user_provided",
                "description": "Custom instructions provided by user",
                "updates": "when_user_modifies",
            }

        return dynamic_info

    def _get_static_sections_info(self, blocks_used: list[str]) -> dict[str, Any]:
        """Get information about static sections that were included in the prompt."""
        static_info = {}

        for block_id in blocks_used:
            if block_id in self.blocks:
                block = self.blocks[block_id]
                if block.block_type == PromptBlockType.STATIC and not block.generator:
                    static_info[block_id] = {
                        "type": "static_block",
                        "category": str(block.category),
                        "description": block.description
                        or f"{block.name} - static content",
                    }

        return static_info

    def _render_block(self, block: PromptBlock) -> str:
        """
        Render a single block's content.

        Args:
            block: Block to render

        Returns:
            Rendered content string
        """
        # Check for block overrides first
        if block.id in self.block_overrides:
            override_data = self.block_overrides[block.id]
            # If content is overridden, use the override
            if "content" in override_data:
                return override_data["content"] or ""
            # If name/description is overridden, we still use the original content logic
            # but could extend this to modify the block object temporarily

        if block.block_type == PromptBlockType.STATIC:
            return block.content or ""

        elif block.block_type == PromptBlockType.DYNAMIC:
            if not block.generator:
                logger.warning(f"Dynamic block '{block.id}' has no generator function")
                return ""

            generator = self._block_generators.get(block.generator)
            if not generator:
                logger.warning(
                    f"Generator function '{block.generator}' not found for block '{block.id}'"
                )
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

    def to_json(self) -> dict[str, Any]:
        """
        Convert builder configuration to JSON-serializable format.

        Returns:
            JSON-serializable dictionary
        """
        return {
            "agent_name": self.agent_name,
            "blocks": [
                block.model_dump() if hasattr(block, "model_dump") else block.dict()
                for block in self.blocks.values()
            ],
            "context_data": {
                k: (v.model_dump() if hasattr(v, "model_dump") else v.dict())
                for k, v in self.context_data.items()
            },
            "include_datetime": self.include_datetime,
            "include_tools": self.include_tools,
            "custom_instructions": self.custom_instructions,
        }

    def list_blocks(self) -> list[PromptBlockMetadata]:
        """
        List all available blocks with metadata.

        Returns:
            List of block metadata
        """
        metadata = []
        for block in self.blocks.values():
            # Generate preview
            preview = ""
            sample_output = None
            variability_description = None
            context_dependencies = []

            if block.content:
                preview = (
                    block.content[:100] + "..."
                    if len(block.content) > 100
                    else block.content
                )
            elif block.generator:
                preview = f"Dynamic content via {block.generator}()"

                # Analyze the generator function to understand its behavior
                generator_info = self._analyze_generator_function(block.generator)
                sample_output = generator_info.get("sample_output")
                variability_description = generator_info.get("variability_description")
                context_dependencies = generator_info.get("context_dependencies", [])

            # Remove XML tags from preview for cleaner display
            preview = re.sub(r"<[^>]+>", "", preview).strip()

            # Determine if block is truly dynamic
            is_dynamic = (
                block.block_type == PromptBlockType.DYNAMIC
                or block.generator is not None
                or block.id in ["tools", "datetime_context"]
            )  # Special built-in dynamic blocks

            metadata.append(
                PromptBlockMetadata(
                    id=block.id,
                    label=block.name,
                    description=block.description or f"{block.name} prompt block",
                    preview=preview,
                    category=block.category,
                    block_type=block.block_type,
                    tags=block.tags,
                    configurable=block.block_type == PromptBlockType.DYNAMIC,
                    required_context=[],  # Could be enhanced to detect required context
                    # Enhanced dynamic/static information
                    is_dynamic=is_dynamic,
                    generator_function=block.generator,
                    context_dependencies=context_dependencies,
                    sample_output=sample_output,
                    variability_description=variability_description,
                )
            )

        return metadata

    def _analyze_generator_function(self, generator_name: str) -> dict[str, Any]:
        """
        Analyze a generator function to understand its behavior and dependencies.

        Args:
            generator_name: Name of the generator function

        Returns:
            Dictionary with analysis results
        """
        analysis = {
            "sample_output": None,
            "variability_description": None,
            "context_dependencies": [],
        }

        # Get the generator function
        generator = self._block_generators.get(generator_name)
        if not generator:
            return analysis

        # Analyze specific known generators
        if generator_name == "get_datetime_context":
            analysis.update(
                {
                    "sample_output": "Current date: 2024-01-15\nCurrent time: 14:30:22\nDay of week: Monday",
                    "variability_description": "Updates with current date and time every time the prompt is built",
                    "context_dependencies": ["system_time"],
                }
            )
        elif generator_name == "get_examples_context":
            analysis.update(
                {
                    "sample_output": "Example 1:\nInput: query=calculate revenue\nOutput: Total revenue: $50,000",
                    "variability_description": "Content depends on examples provided during prompt assembly",
                    "context_dependencies": ["examples_list"],
                }
            )
        elif generator_name == "get_custom_context":
            analysis.update(
                {
                    "sample_output": "User info:\n  name: John Doe\n  role: Account Manager",
                    "variability_description": "Content depends on additional context data provided",
                    "context_dependencies": ["additional_context", "user_data"],
                }
            )

        else:
            # Generic analysis for unknown generators
            try:
                import inspect

                sig = inspect.signature(generator)
                params = list(sig.parameters.keys())
                analysis["context_dependencies"] = params
                analysis["variability_description"] = (
                    f"Dynamic content generated by {generator_name} function"
                )
            except Exception:
                pass

        return analysis

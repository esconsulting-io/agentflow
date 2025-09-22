"""
Pydantic models for the prompt builder system.

These models define the structure for prompt blocks, metadata, and builder configuration.
"""

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .prompt_models import PromptContext


class PromptBlockType(str, Enum):
    """Types of prompt blocks."""

    STATIC = "static"  # Static string content
    DYNAMIC = "dynamic"  # Function that generates content
    CONTEXT = "context"  # Context-dependent content


class PromptBlockCategory(str, Enum):
    """Categories of prompt blocks."""

    CORE = "core"
    CAPABILITIES = "capabilities"
    EXECUTION = "execution"
    CONTEXT = "context"


class PromptBlock(BaseModel):
    """Represents a single prompt block."""

    id: str = Field(..., description="Unique identifier for the block")
    name: str = Field(..., description="Human-readable name")
    category: PromptBlockCategory = Field(..., description="Block category")
    block_type: PromptBlockType = Field(..., description="Type of block")
    content: str | None = Field(None, description="Static content for static blocks")
    generator: str | None = Field(None, description="Function name for dynamic blocks")
    description: str | None = Field(
        None, description="Description of what this block does"
    )
    tags: list[str] = Field(
        default_factory=list, description="Tags for filtering and search"
    )
    dependencies: list[str] = Field(
        default_factory=list, description="IDs of blocks this depends on"
    )
    priority: int = Field(0, description="Priority for ordering (higher = earlier)")
    enabled: bool = Field(True, description="Whether this block is enabled")

    model_config = ConfigDict(extra="allow")


class PromptBlockMetadata(BaseModel):
    """Metadata about a prompt block for frontend display."""

    id: str = Field(..., description="Block identifier")
    label: str = Field(..., description="Display label")
    description: str = Field(..., description="Description of the block")
    preview: str = Field(..., description="Preview snippet of the block content")
    category: PromptBlockCategory = Field(..., description="Block category")
    block_type: PromptBlockType = Field(..., description="Type of block")
    tags: list[str] = Field(default_factory=list, description="Tags for filtering")
    configurable: bool = Field(
        False, description="Whether the block accepts configuration"
    )
    required_context: list[str] = Field(
        default_factory=list, description="Required context types"
    )

    # New fields for better dynamic/static communication
    is_dynamic: bool = Field(False, description="Whether content changes at runtime")
    generator_function: str | None = Field(
        None, description="Name of generator function for dynamic blocks"
    )
    context_dependencies: list[str] = Field(
        default_factory=list, description="Context variables this block depends on"
    )
    sample_output: str | None = Field(
        None, description="Sample of what dynamic content looks like"
    )
    variability_description: str | None = Field(
        None, description="Description of how content varies"
    )


class PromptBuilderConfig(BaseModel):
    """Configuration for the prompt builder."""

    agent_name: str = Field(..., description="Name of the agent")
    blocks: list[PromptBlock] = Field(
        default_factory=list, description="Blocks to include"
    )
    context_data: dict[str, PromptContext] = Field(
        default_factory=dict, description="Context data"
    )
    include_datetime: bool = Field(
        True, description="Whether to include datetime context"
    )
    include_tools: bool = Field(True, description="Whether to include tool information")
    custom_instructions: str | None = Field(
        None, description="Custom instructions to append"
    )

    model_config = ConfigDict(extra="allow")


class PromptAssemblyResult(BaseModel):
    """Result of prompt assembly."""

    prompt: str = Field(..., description="The assembled prompt")
    blocks_used: list[str] = Field(..., description="IDs of blocks that were used")
    tokens_estimated: int | None = Field(None, description="Estimated token count")
    metadata: dict[str, Any] = Field(
        default_factory=dict, description="Additional metadata"
    )

    def preview(self, max_length: int = 500) -> str:
        """Get a preview of the prompt."""
        if len(self.prompt) <= max_length:
            return self.prompt
        return self.prompt[:max_length] + "..."

    def to_json(self) -> dict[str, Any]:
        """Convert to JSON-serializable format."""
        return {
            "prompt": self.prompt,
            "blocks_used": self.blocks_used,
            "tokens_estimated": self.tokens_estimated,
            "metadata": self.metadata,
            "preview": self.preview(),
        }

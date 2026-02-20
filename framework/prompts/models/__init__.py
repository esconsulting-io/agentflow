"""
Pydantic models for the prompt system.
"""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class PromptResult(BaseModel):
    """Result of building a prompt."""

    prompt: str = Field(..., description="The assembled prompt text")
    blocks_used: list[str] = Field(default_factory=list, description="IDs of blocks used")
    token_count: int | None = Field(None, description="Estimated token count")
    metadata: dict[str, Any] = Field(default_factory=dict, description="Additional metadata")

    def preview(self, max_length: int = 500) -> str:
        """Get a preview of the prompt."""
        if len(self.prompt) <= max_length:
            return self.prompt
        return self.prompt[:max_length] + "..."


class PromptBlock(BaseModel):
    """
    Unified prompt block model for both configuration and metadata.
    
    Used for:
    - Block configuration in PromptBuilder (with enabled, priority)
    - Block metadata listing (with generator_function, is_dynamic)
    """

    id: str = Field(..., description="Block identifier")
    name: str = Field(..., description="Human-readable name")
    description: str = Field("", description="Block description")
    category: str = Field("core", description="Block category")
    content: str = Field("", description="Block content (empty for dynamic blocks)")
    block_type: str = Field("static", description="Block type: static or dynamic")
    tags: list[str] = Field(default_factory=list, description="Tags for filtering")
    
    # Generator info (for dynamic blocks)
    generator: str | None = Field(None, description="Generator function name")
    generator_function: str | None = Field(None, description="Generator function name")
    
    # Builder configuration fields
    priority: int = Field(0, description="Priority for ordering")
    enabled: bool = Field(True, description="Whether enabled in builder")

    model_config = ConfigDict(extra="allow")

    @property
    def is_dynamic(self) -> bool:
        """Whether this block generates content at runtime."""
        return self.block_type == "dynamic"


class PromptContext(BaseModel):
    """Base context model for prompt injection."""

    name: str | None = Field(None, description="Context name")
    priority: int = Field(0, description="Priority for ordering")

    model_config = ConfigDict(extra="allow")


class UserContext(PromptContext):
    """Context about the current user."""

    name: str = Field(..., description="User's name")
    title: str | None = Field(None, description="User's job title")
    role: str | None = Field(None, description="User's role")
    use_case: str | None = Field(None, description="Primary use case")
    preferences: dict[str, Any] | None = Field(None, description="User preferences")


from framework.prompts.models.salesforce_models import (
    SalesforceDataContext,
    SalesforceOperationContext,
    SalesforceOrgContext,
)

__all__ = [
    "PromptResult",
    "PromptBlock",
    "PromptContext",
    "UserContext",
    "SalesforceDataContext",
    "SalesforceOperationContext",
    "SalesforceOrgContext",
]

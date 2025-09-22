"""
Pydantic models for prompt context injection.

These models provide structured ways to inject dynamic context into prompts
while maintaining type safety and validation.
"""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class PromptContext(BaseModel):
    """Base context model for prompt injection."""

    name: str | None = Field(None, description="Context name for debugging")
    priority: int = Field(
        0, description="Priority for context ordering (higher = earlier)"
    )


class UserContext(PromptContext):
    """Context about the end user of the agent."""

    name: str = Field(..., description="User's name")
    title: str | None = Field(None, description="User's job title")
    role: str | None = Field(None, description="User's role in organization")
    use_case: str | None = Field(None, description="Primary use case for the agent")
    preferences: dict[str, Any] | None = Field(None, description="User preferences")

    model_config = ConfigDict(extra="allow")


class TeamContext(PromptContext):
    """Context about the user's team or organization."""

    team_name: str = Field(..., description="Name of the team")
    department: str | None = Field(None, description="Department name")
    goals: list[str] | None = Field(None, description="Team goals and objectives")
    processes: list[str] | None = Field(None, description="Team processes or workflows")
    tools_used: list[str] | None = Field(
        None, description="Tools and systems the team uses"
    )

    model_config = ConfigDict(extra="allow")


class ProductContext(PromptContext):
    """Context about products or services being used."""

    products_used: list[str] = Field(
        ..., description="List of products or services in use"
    )
    usage_summary: str | None = Field(
        None, description="Summary of how products are used"
    )
    integrations: list[str] | None = Field(None, description="Integrations in place")
    data_sources: list[str] | None = Field(None, description="Connected data sources")

    model_config = ConfigDict(extra="allow")


class CompanyContext(PromptContext):
    """Context about the company or organization."""

    company_name: str = Field(..., description="Company name")
    industry: str | None = Field(None, description="Industry vertical")
    size: str | None = Field(
        None, description="Company size (startup, SMB, enterprise)"
    )
    platform_name: str | None = Field(
        None, description="Platform the agent is integrated with"
    )
    platform_description: str | None = Field(
        None, description="Description of the platform"
    )

    model_config = ConfigDict(extra="allow")


class TaskContext(PromptContext):
    """Context about the specific task or session."""

    task_type: str = Field(..., description="Type of task being performed")
    session_goal: str | None = Field(None, description="Goal for the current session")
    constraints: list[str] | None = Field(
        None, description="Any constraints or limitations"
    )
    expected_output: str | None = Field(
        None, description="Expected output format or type"
    )

    model_config = ConfigDict(extra="allow")

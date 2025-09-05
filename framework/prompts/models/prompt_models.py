"""
Pydantic models for prompt context injection.

These models provide structured ways to inject dynamic context into prompts
while maintaining type safety and validation.
"""

from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field, ConfigDict


class PromptContext(BaseModel):
    """Base context model for prompt injection."""
    
    name: Optional[str] = Field(None, description="Context name for debugging")
    priority: int = Field(0, description="Priority for context ordering (higher = earlier)")


class UserContext(PromptContext):
    """Context about the end user of the agent."""
    
    name: str = Field(..., description="User's name")
    title: Optional[str] = Field(None, description="User's job title")
    role: Optional[str] = Field(None, description="User's role in organization")
    use_case: Optional[str] = Field(None, description="Primary use case for the agent")
    preferences: Optional[Dict[str, Any]] = Field(None, description="User preferences")
    
    model_config = ConfigDict(extra="allow")


class TeamContext(PromptContext):
    """Context about the user's team or organization."""
    
    team_name: str = Field(..., description="Name of the team")
    department: Optional[str] = Field(None, description="Department name")
    goals: Optional[List[str]] = Field(None, description="Team goals and objectives")
    processes: Optional[List[str]] = Field(None, description="Team processes or workflows")
    tools_used: Optional[List[str]] = Field(None, description="Tools and systems the team uses")
    
    model_config = ConfigDict(extra="allow")


class ProductContext(PromptContext):
    """Context about products or services being used."""
    
    products_used: List[str] = Field(..., description="List of products or services in use")
    usage_summary: Optional[str] = Field(None, description="Summary of how products are used")
    integrations: Optional[List[str]] = Field(None, description="Integrations in place")
    data_sources: Optional[List[str]] = Field(None, description="Connected data sources")
    
    model_config = ConfigDict(extra="allow")


class CompanyContext(PromptContext):
    """Context about the company or organization."""
    
    company_name: str = Field(..., description="Company name")
    industry: Optional[str] = Field(None, description="Industry vertical")
    size: Optional[str] = Field(None, description="Company size (startup, SMB, enterprise)")
    platform_name: Optional[str] = Field(None, description="Platform the agent is integrated with")
    platform_description: Optional[str] = Field(None, description="Description of the platform")
    
    model_config = ConfigDict(extra="allow")


class TaskContext(PromptContext):
    """Context about the specific task or session."""
    
    task_type: str = Field(..., description="Type of task being performed")
    session_goal: Optional[str] = Field(None, description="Goal for the current session")
    constraints: Optional[List[str]] = Field(None, description="Any constraints or limitations")
    expected_output: Optional[str] = Field(None, description="Expected output format or type")
    
    model_config = ConfigDict(extra="allow") 
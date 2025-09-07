"""
Meetings-specific context models for prompt injection.

These models provide structured context specifically for meetings operations,
enabling more precise and relevant prompt generation.
"""

from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field, ConfigDict

from .prompt_models import PromptContext


class MeetingsOrgContext(PromptContext):
    """Context about the meetings organization and environment."""

    meeting_platforms: List[str] = Field(default_factory=lambda: ["Zoom", "Google Meet", "Teams", "Webex"], description="Available meeting platforms")
    timezone: str = Field("America/New_York", description="Primary timezone for the organization")
    business_hours: Optional[Dict[str, str]] = Field(None, description="Business hours configuration")
    meeting_purposes: Optional[List[str]] = Field(None, description="Common meeting purpose categories")
    attendee_domains: Optional[List[str]] = Field(None, description="Common email domains for attendees")
    calendar_integration: Optional[str] = Field(None, description="Primary calendar system (Google, Outlook, etc.)")
    recording_policy: Optional[str] = Field(None, description="Meeting recording policy")

    model_config = ConfigDict(extra="allow")


class MeetingsOperationContext(PromptContext):
    """Context about the specific meetings operation being performed."""

    operation_type: str = Field(..., description="Type of operation (search, analysis, scheduling, follow_up)")
    time_frame: Optional[str] = Field(None, description="Time frame context (today, this_week, this_month, etc.)")
    user_role: str = Field("customer_success", description="User's role context (customer_success, sales, executive, etc.)")
    focus_area: Optional[str] = Field(None, description="Primary focus area (client_meetings, internal_meetings, follow_ups, etc.)")
    expected_volume: Optional[str] = Field(None, description="Expected result volume (few, many, all)")
    business_context: Optional[str] = Field(None, description="Business context for the operation")
    stakeholder_interests: Optional[List[str]] = Field(None, description="What stakeholders are interested in the results")

    model_config = ConfigDict(extra="allow")


class MeetingsDataContext(PromptContext):
    """Context about meetings data structure and relationships."""

    common_attendees: Optional[List[str]] = Field(None, description="Frequently mentioned attendees or clients")
    key_clients: Optional[List[str]] = Field(None, description="Important client accounts")
    meeting_patterns: Optional[Dict[str, Any]] = Field(None, description="Common meeting patterns and cadences")
    follow_up_processes: Optional[List[str]] = Field(None, description="Standard follow-up processes")
    rating_scale: Optional[Dict[str, str]] = Field(None, description="Rating scale interpretation")
    purpose_mappings: Optional[Dict[str, str]] = Field(None, description="Meeting purpose definitions and goals")
    timezone_handling: Optional[str] = Field(None, description="How to handle timezone conversions")

    model_config = ConfigDict(extra="allow")

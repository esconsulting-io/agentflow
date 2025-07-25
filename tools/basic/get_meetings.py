"""Get meetings tool for retrieving upcoming meetings."""

import logging
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any
from framework.decorators import tool

# Setup logger for this module
logger = logging.getLogger(__name__)

@tool(
    agent="MasterAgent",
    name="get_meetings",
    description="Retrieves upcoming meetings with optional filtering by count, timeframe, and other criteria",
    tags=["meetings", "calendar", "schedule"],
    group="Calendar",
    icon="calendar_days"
)
async def get_meetings(
    count: Optional[int] = 5,
    days_ahead: Optional[int] = 7,
    include_past: Optional[bool] = False
) -> str:
    """Gets upcoming meetings from the user's calendar.

    Args:
        count: Maximum number of meetings to return (default: 5)
        days_ahead: Number of days to look ahead (default: 7)
        include_past: Whether to include past meetings (default: False)

    Returns:
        JSON formatted meeting data
    """
    try:
        logger.info(f"Getting meetings: count={count}, days_ahead={days_ahead}, include_past={include_past}")
        
        # Generate mock meeting data that matches SMeetingSlat structure
        mock_meetings = _generate_mock_meetings(count, days_ahead, include_past)
        
        # Format as JSON
        meeting_json = _format_meetings_as_json(mock_meetings)
        
        logger.info(f"Retrieved {len(mock_meetings)} meetings")
        return meeting_json
        
    except Exception as e:
        logger.error(f"Error retrieving meetings: {e}")
        return f"Error retrieving meetings: {str(e)}"

def _generate_mock_meetings(count: int, days_ahead: int, include_past: bool) -> List[Dict[str, Any]]:
    """Generate mock meeting data matching SMeetingSlat structure."""
    
    meetings = []
    base_time = datetime.now()
    
    # Sample meeting data with realistic content
    meeting_templates = [
        {
            "name": "Sprint Planning",
            "purpose": {"uuid": "purpose-1", "name": "Planning", "color": "#3B82F6"},
            "description": "Q4 sprint planning session",
        },
        {
            "name": "Product Review",
            "purpose": {"uuid": "purpose-2", "name": "Review", "color": "#10B981"},
            "description": "Monthly product review meeting",
        },
        {
            "name": "Client Standup - Acme Corp",
            "purpose": {"uuid": "purpose-3", "name": "Client Meeting", "color": "#F59E0B"},
            "description": "Weekly standup with Acme Corp team",
        },
        {
            "name": "1:1 with Sarah",
            "purpose": {"uuid": "purpose-4", "name": "1:1", "color": "#8B5CF6"},
            "description": "Weekly 1:1 check-in",
        },
        {
            "name": "Architecture Review",
            "purpose": {"uuid": "purpose-5", "name": "Technical", "color": "#EF4444"},
            "description": "System architecture discussion",
        },
        {
            "name": "Sales Demo - New Client",
            "purpose": {"uuid": "purpose-6", "name": "Sales", "color": "#06B6D4"},
            "description": "Product demo for potential client",
        },
        {
            "name": "Team Retrospective",
            "purpose": {"uuid": "purpose-7", "name": "Retrospective", "color": "#84CC16"},
            "description": "Sprint retrospective meeting",
        }
    ]
    
    for i in range(count):
        template = meeting_templates[i % len(meeting_templates)]
        
        # Calculate meeting time
        if include_past and i < count // 3:
            # Some past meetings
            start_time = base_time - timedelta(days=i, hours=2)
        else:
            # Future meetings spread across the timeframe
            days_offset = (i * days_ahead) // count
            hours_offset = (i % 3) * 2 + 9  # 9am, 11am, 1pm, etc.
            start_time = base_time + timedelta(days=days_offset, hours=hours_offset - base_time.hour, minutes=-base_time.minute)
        
        end_time = start_time + timedelta(hours=1)  # 1 hour meetings
        
        meeting = {
            "uuid": f"meeting-{i+1}",
            "name": f"{template['name']} #{i+1}" if i > 0 else template["name"],
            "description": template["description"],
            "startDateTime": start_time.isoformat(),
            "endDateTime": end_time.isoformat(),
            "timezone": "America/New_York",
            "stage": "confirmed",
            "purpose": template["purpose"],
            "rating": {
                "uuid": f"rating-{i+1}",
                "rating": (i % 5) + 1,  # 1-5 rating
                "updatedBy": {
                    "userId": "user-123",
                    "email": "john.doe@company.com",
                    "firstName": "John",
                    "lastName": "Doe"
                }
            },
            "closestRecord": {
                "id": f"record-{i+1}",
                "name": f"Client Account {i+1}",
                "type": "Account"
            } if i % 2 == 0 else None,  # Some meetings have linked records
            "attendees": [
                {
                    "uuid": f"attendee-{i+1}-1",
                    "name": "John Doe",
                    "email": "john.doe@company.com",
                    "hasAttended": True,
                    "responseStatus": "accepted",
                    "isInternal": True
                },
                {
                    "uuid": f"attendee-{i+1}-2",
                    "name": f"Client User {i+1}",
                    "email": f"client{i+1}@example.com",
                    "hasAttended": True,
                    "responseStatus": "accepted",
                    "isInternal": False
                }
            ]
        }
        
        meetings.append(meeting)
    
    return meetings

def _format_meetings_as_json(meetings: List[Dict[str, Any]]) -> str:
    """Format meetings as structured JSON for the UI."""
    
    if not meetings:
        return "No meetings found for the specified criteria."
    
    # Convert meetings to formatted JSON string
    import json
    
    result = {
        "meetings": meetings,
        "count": len(meetings),
        "summary": f"Found {len(meetings)} meeting{'s' if len(meetings) != 1 else ''}"
    }
    
    return json.dumps(result, indent=2) 
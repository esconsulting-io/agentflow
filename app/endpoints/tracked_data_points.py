"""
API endpoints for tracked data points management.

Tracked data points are dynamic data elements that can be referenced in prompts
using @[data_point_name] syntax. They provide real-time or computed values
that can be injected into prompts before LLM processing.
"""

import logging

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/tracked-data-points", tags=["tracked-data-points"])


# Response Models
class TrackedDataPoint(BaseModel):
    id: str
    name: str
    description: str
    category: str
    icon: str | None = None
    icon_variant: str | None = "outline"
    icon_color: str | None = None
    example_usage: str | None = None


class TrackedDataPointValue(BaseModel):
    id: str
    name: str
    value: str
    resolved_at: str


class ResolveDataPointsRequest(BaseModel):
    tracked_data_point_ids: list[str]


class ResolveDataPointsResponse(BaseModel):
    resolved_data_points: list[TrackedDataPointValue]


# Mock data - in production this would come from various data sources
MOCK_TRACKED_DATA_POINTS = [
    # Salesforce-related data points
    TrackedDataPoint(
        id="salesforce_my_accounts",
        name="my_accounts",
        description="List of accounts currently assigned to the user",
        category="salesforce",
        icon="BuildingOfficeIcon",
        icon_color="blue",
        example_usage="I manage the following accounts: @my_accounts",
    ),
    TrackedDataPoint(
        id="salesforce_open_opportunities",
        name="open_opportunities",
        description="Current open opportunities with high probability",
        category="salesforce",
        icon="CurrencyDollarIcon",
        icon_color="green",
        example_usage="My top opportunities are: @open_opportunities",
    ),
    TrackedDataPoint(
        id="salesforce_at_risk_accounts",
        name="at_risk_accounts",
        description="Accounts flagged as at-risk for churn",
        category="salesforce",
        icon="ExclamationTriangleIcon",
        icon_color="red",
        example_usage="Accounts requiring attention: @at_risk_accounts",
    ),
    # Customer health and metrics
    TrackedDataPoint(
        id="customer_health_score",
        name="health_score",
        description="Overall customer health score based on usage and engagement",
        category="metrics",
        icon="HeartIcon",
        icon_color="pink",
        example_usage="Customer health is currently: @health_score",
    ),
    TrackedDataPoint(
        id="product_usage_trend",
        name="product_usage",
        description="Recent product usage trends and statistics",
        category="metrics",
        icon="ChartBarIcon",
        icon_color="purple",
        example_usage="Usage has been trending: @product_usage",
    ),
    # Support and issues
    TrackedDataPoint(
        id="support_tickets_summary",
        name="open_tickets",
        description="Summary of open support tickets and their status",
        category="support",
        icon="TicketIcon",
        icon_color="orange",
        example_usage="Current support issues: @open_tickets",
    ),
    # General business context
    TrackedDataPoint(
        id="quarter_goals",
        name="quarter_goals",
        description="Current quarter's goals and progress",
        category="business",
        icon="TargetIcon",
        icon_color="indigo",
        example_usage="This quarter we're focusing on: @quarter_goals",
    ),
    TrackedDataPoint(
        id="recent_wins",
        name="recent_wins",
        description="Recent successful deals or achievements",
        category="business",
        icon="TrophyIcon",
        icon_color="yellow",
        example_usage="Recent successes include: @recent_wins",
    ),
]


@router.get("/", response_model=list[TrackedDataPoint])
async def get_tracked_data_points():
    """
    Get all available tracked data points that can be referenced in prompts.
    """
    try:
        return MOCK_TRACKED_DATA_POINTS
    except Exception as e:
        logger.error(f"Error fetching tracked data points: {e}")
        raise HTTPException(
            status_code=500, detail="Failed to fetch tracked data points"
        )


@router.get("/agent/{agent_id}", response_model=list[TrackedDataPoint])
async def get_agent_tracked_data_points(agent_id: str):
    """
    Get tracked data points relevant for a specific agent.
    For now, returns all data points. In production, this would filter
    based on agent capabilities and context.
    """
    try:
        # TODO: Filter data points based on agent type and capabilities
        # For Salesforce agent, prioritize salesforce category data points
        # For support agent, prioritize support category data points, etc.
        return MOCK_TRACKED_DATA_POINTS
    except Exception as e:
        logger.error(f"Error fetching agent tracked data points: {e}")
        raise HTTPException(
            status_code=500, detail="Failed to fetch agent tracked data points"
        )


@router.post("/resolve", response_model=ResolveDataPointsResponse)
async def resolve_tracked_data_points(request: ResolveDataPointsRequest):
    """
    Resolve tracked data point IDs to their current values.
    This is where the actual data fetching/computation would happen.
    """
    try:
        resolved_values = []

        for data_point_id in request.tracked_data_point_ids:
            # Find the data point definition
            data_point = next(
                (dp for dp in MOCK_TRACKED_DATA_POINTS if dp.id == data_point_id), None
            )

            if not data_point:
                logger.warning(f"Tracked data point not found: {data_point_id}")
                continue

            # Mock resolution - in production this would fetch real data
            mock_value = get_mock_value_for_data_point(data_point_id)

            resolved_values.append(
                TrackedDataPointValue(
                    id=data_point_id,
                    name=data_point.name,
                    value=mock_value,
                    resolved_at=f"{__import__('datetime').datetime.now().isoformat()}Z",
                )
            )

        return ResolveDataPointsResponse(resolved_data_points=resolved_values)

    except Exception as e:
        logger.error(f"Error resolving tracked data points: {e}")
        raise HTTPException(
            status_code=500, detail="Failed to resolve tracked data points"
        )


def get_mock_value_for_data_point(data_point_id: str) -> str:
    """
    Get mock values for tracked data points.
    In production, this would integrate with actual data sources.
    """
    mock_values = {
        "salesforce_my_accounts": "Acme Corp (45% health score), TechStart Inc (78% health score), Global Solutions Ltd (92% health score)",
        "salesforce_open_opportunities": "Q4 Enterprise Deal - $250K (85% probability), Platform Expansion - $120K (70% probability), Annual Renewal - $180K (95% probability)",
        "salesforce_at_risk_accounts": "MegaCorp Industries (contract expires in 30 days, low engagement), StartupXYZ (support tickets increased 300%)",
        "customer_health_score": "78% (Good) - based on daily active users (↑15%), feature adoption (↑8%), support ticket volume (↓12%)",
        "product_usage_trend": "Trending upward: 23% increase in daily active users, 45% growth in API calls, new feature adoption at 67%",
        "support_tickets_summary": "12 open tickets: 3 high priority (avg age: 2 days), 5 medium priority (avg age: 4 days), 4 low priority (avg age: 8 days)",
        "quarter_goals": "Q4 2024: Achieve $2M ARR (currently at $1.7M), onboard 50 new enterprise customers (38 completed), launch advanced analytics feature",
        "recent_wins": "Closed $500K enterprise deal with Fortune 500 company, achieved 99.9% uptime this month, launched new integration with Slack",
    }

    return mock_values.get(data_point_id, f"[Mock value for {data_point_id}]")

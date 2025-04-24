from typing import Optional
from pydantic import BaseModel
from tools import tool

class AccountSummaryInput(BaseModel):
    account_name: str
    include_health_score: Optional[bool] = True
    include_usage: Optional[bool] = True
    include_risks: Optional[bool] = True
    include_opportunities: Optional[bool] = True
    include_next_best_summary: Optional[bool] = True

@tool(tags=["account", "analytics", "summary", "customer", "insights", "metrics", "health", "opportunities"], group="Account Analytics")
def get_account_summary(
    account_name: str,
    include_health_score: bool = True,
    include_usage: bool = True,
    include_risks: bool = True,
    include_opportunities: bool = True,
    include_next_best_summary: bool = True
) -> dict:
    """
    Generate a comprehensive summary of a customer account.
    
    Args:
        account_name: Name of the account to generate summary for
        include_health_score: Whether to include health score information
        include_usage: Whether to include usage statistics
        include_risks: Whether to include risk factors
        include_opportunities: Whether to include opportunity information
        include_next_best_summary: Whether to include AI-generated next best actions
        
    Returns:
        dict: Account summary containing various metrics and insights
    """
    # Mock data - this would be replaced with real API calls
    mock_data = {
        "account_name": account_name,
        "health_score": 85,
        "health_trend": "improving",
        "last_updated": "2024-04-23T14:00:00Z",
        "key_metrics": {
            "active_users": 150,
            "license_utilization": 78,
            "support_tickets": 12,
            "response_time": "2.5 hours"
        },
        "risks": [
            "Decreasing usage in last 30 days",
            "Multiple support escalations",
            "Contract renewal in 45 days"
        ],
        "opportunities": [
            "Potential for 50 additional licenses",
            "Feature adoption below industry average",
            "Upsell opportunity for premium support"
        ],
        "recent_activities": [
            "QBR completed on 2024-04-15",
            "Support ticket resolved on 2024-04-20",
            "New feature adoption started on 2024-04-22"
        ],
        "next_best_actions": [
            {
                "action": "Schedule executive check-in",
                "priority": "High",
                "rationale": "Contract renewal approaching and usage has decreased",
                "impact": "Prevent churn risk and strengthen relationship"
            },
            {
                "action": "Propose feature adoption program",
                "priority": "Medium",
                "rationale": "Feature adoption is below industry average",
                "impact": "Increase product value and stickiness"
            },
            {
                "action": "Review support ticket patterns",
                "priority": "Medium",
                "rationale": "Multiple support escalations indicate potential issues",
                "impact": "Improve customer experience and reduce support burden"
            }
        ]
    }
    
    # Generate summary text based on requested sections
    summary_parts = []
    
    # Account overview
    summary_parts.append(f"Account Summary for {account_name}")
    summary_parts.append("-" * 50)
    
    # Health score section
    if include_health_score:
        summary_parts.append(f"\nHealth Score: {mock_data['health_score']}/100 ({mock_data['health_trend']})")
        summary_parts.append(f"Last Updated: {mock_data['last_updated']}")
    
    # Usage section
    if include_usage:
        summary_parts.append("\nKey Metrics:")
        summary_parts.append(f"- Active Users: {mock_data['key_metrics']['active_users']}")
        summary_parts.append(f"- License Utilization: {mock_data['key_metrics']['license_utilization']}%")
        summary_parts.append(f"- Open Support Tickets: {mock_data['key_metrics']['support_tickets']}")
        summary_parts.append(f"- Average Response Time: {mock_data['key_metrics']['response_time']}")
    
    # Risks section
    if include_risks:
        summary_parts.append("\nRisk Factors:")
        for risk in mock_data['risks']:
            summary_parts.append(f"- {risk}")
    
    # Opportunities section
    if include_opportunities:
        summary_parts.append("\nOpportunities:")
        for opportunity in mock_data['opportunities']:
            summary_parts.append(f"- {opportunity}")
    
    # Next best actions section
    if include_next_best_summary:
        summary_parts.append("\nRecommended Next Best Actions:")
        for action in mock_data['next_best_actions']:
            summary_parts.append(f"- {action['action']} (Priority: {action['priority']})")
            summary_parts.append(f"  Rationale: {action['rationale']}")
            summary_parts.append(f"  Impact: {action['impact']}")
    
    # Recent activities
    summary_parts.append("\nRecent Activities:")
    for activity in mock_data['recent_activities']:
        summary_parts.append(f"- {activity}")
    
    # Combine all parts
    summary_text = "\n".join(summary_parts)
    
    return {
        "summary": summary_text,
        "raw_data": mock_data
    } 
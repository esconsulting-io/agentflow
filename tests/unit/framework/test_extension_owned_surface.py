from __future__ import annotations

from agentflow_core.artifacts.defaults import load_artifact_defaults
from agentflow_core.skills.defaults import load_skill_defaults
from agentflow_core.tools.discovery import import_tool_modules
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.result_summarizers import _REGISTRY as cached_tool_registry
from agentflow_core.workers.scheduled_job_catalog import get_scheduled_job_specs

_EXTENSION_AGENT_NAMES = frozenset(
    {
        "EmailsAgent",
        "MeetingsAgent",
        "RecordsAgent",
        "SnowflakeAgent",
        "TasksAgent",
    }
)

_EXTENSION_TOOL_NAMES = frozenset(
    {
        "account_summary",
        "batch_create_records",
        "batch_delete_records",
        "batch_update_records",
        "company_news",
        "create_automation",
        "create_linear_issue",
        "create_meeting",
        "create_task",
        "create_custom_field",
        "create_record",
        "delete_record",
        "delete_automation",
        "delete_meeting",
        "delete_task",
        "describe_picklist",
        "generate_account_recommendations",
        "get_account_activity_timeline",
        "get_account_information",
        "get_churn_likelihood",
        "get_company_filings_sec",
        "get_company_news_newsapi",
        "get_company_technology_stack",
        "get_contact_activity_timeline",
        "get_contact_information",
        "get_email",
        "get_email_attachment",
        "get_automation",
        "get_meeting_note",
        "get_opportunity_activity_timeline",
        "get_opportunity_information",
        "get_slack_channel_history",
        "get_slack_thread_replies",
        "get_record",
        "get_record_fields",
        "get_task",
        "get_thread_participants",
        "get_transcript",
        "get_transcript_summary",
        "get_view",
        "list_custom_object_schemas",
        "launch_automation",
        "list_automation_events",
        "list_automations",
        "list_records",
        "list_slack_channels",
        "list_tasks",
        "list_views",
        "record_metric_drilldown",
        "pause_automation",
        "publish_recommendations",
        "resolve_users",
        "resume_automation",
        "run_automation_now",
        "check_availability",
        "edit_meeting_purpose",
        "email_threads",
        "emails",
        "manage_email",
        "manage_recording_bot",
        "meeting_purposes",
        "search_company_job_postings",
        "search_company_opencorporates",
        "search_company_reddit",
        "search_company_x_mentions",
        "search_custom_objects",
        "search_records",
        "search_meetings",
        "search_transcripts",
        "send_email",
        "delete_slack_message",
        "read_slack_conversation",
        "search_slack_conversations",
        "search_slack_messages",
        "search_slack_users",
        "send_slack_message",
        "set_slack_reaction",
        "update_slack_message",
        "update_account_owner",
        "update_automation",
        "update_contact_account",
        "update_record",
        "update_record_field",
        "set_task_completion",
        "update_task",
        "update_meeting",
    }
)

_EXTENSION_ARTIFACT_NAMES = frozenset(
    {
        "account_activity_timeline",
        "calendar",
        "account_recommendations",
        "account_summary",
        "automation",
        "churn_likelihood",
        "company_news",
        "contact_activity_timeline",
        "crm_batch_result",
        "crm_batch_change",
        "crm_change",
        "draft_linear_issue",
        "draft_meeting_invite",
        "draft_slack_message",
        "draft_task",
        "draft_custom_field",
        "opportunity_activity_timeline",
        "recommendations",
        "records_table",
        "slack_channel_history",
        "slack_thread_history",
        "tasks_table",
    }
)

_EXTENSION_SKILL_NAMES = frozenset(
    {
        "customer-communications-playbook",
        "email-drafting",
        "emails-agent-playbook",
        "meetings-agent-playbook",
        "records-agent-playbook",
        "research-agent-guidance",
        "snowflake-agent-playbook",
        "snowflake-tenant-data-model",
    }
)


def test_generic_distribution_excludes_extension_owned_runtime_surface() -> None:
    from agentflow_core.agents.agent_factory import AgentFactory
    from agentflow_core.bundled.agents import register_agent_implementations
    from agentflow_core.bundled.agents.default_sub_agent import DefaultSubAgent
    from agentflow_core.bundled.agents.tool_defaults import SYSTEM_AGENT_TOOL_DEFAULTS

    register_agent_implementations()
    import_tool_modules()

    implementations = AgentFactory.list_implementations()
    assert _EXTENSION_AGENT_NAMES.isdisjoint(implementations)
    assert _EXTENSION_AGENT_NAMES.isdisjoint(SYSTEM_AGENT_TOOL_DEFAULTS)
    assert _EXTENSION_AGENT_NAMES.isdisjoint(DefaultSubAgent._sub_agent_definition.parents)

    registered_tools = {tool.name for tool in tool_registry.list_all_tools()}
    assert registered_tools.isdisjoint(_EXTENSION_TOOL_NAMES)
    assert "list_tasks" not in cached_tool_registry
    assert {"emails", "email_threads", "search_meetings"}.isdisjoint(cached_tool_registry)
    assert "get_slack_channel_history" not in cached_tool_registry
    assert "get_slack_thread_replies" not in cached_tool_registry

    artifacts = {artifact.name for artifact in load_artifact_defaults()}
    assert artifacts.isdisjoint(_EXTENSION_ARTIFACT_NAMES)

    skills = {skill.name for skill in load_skill_defaults()}
    assert skills.isdisjoint(_EXTENSION_SKILL_NAMES)

    scheduled_job_types = {spec["job_type"] for spec in get_scheduled_job_specs()}
    assert scheduled_job_types.isdisjoint(
        {"account_news_refresh", "account_summary_refresh", "recommendation_generation"}
    )

    from agentflow_core.app.asgi import app

    route_paths = {route.path for route in app.routes}
    assert "/api/v1/activity/timeline" not in route_paths
    assert "/api/v1/artifacts/{artifact_id}/automation" not in route_paths
    assert "/api/v1/artifacts/{artifact_id}/automation/launch" not in route_paths
    assert "/api/v1/artifacts/{artifact_id}/automation/pause" not in route_paths
    assert "/api/v1/artifacts/{artifact_id}/automation/resume" not in route_paths
    assert "/api/v1/artifacts/{artifact_id}/automation/run-now" not in route_paths
    assert "/api/v1/artifacts/{artifact_id}/create-linear-issue" not in route_paths
    assert "/api/v1/artifacts/{artifact_id}/create-task" not in route_paths
    assert "/api/v1/recommendations/generate" not in route_paths
    assert "/api/v1/recommendations/runs" not in route_paths
    assert "/api/v1/recommendations/settings" not in route_paths
    assert "/api/v1/tasks/" not in route_paths
    assert "/api/v1/emails/query" not in route_paths
    assert "/api/v1/emails/draft-email" not in route_paths
    assert "/api/v1/artifacts/{artifact_id}/schedule-meeting" not in route_paths
    assert "/api/v1/artifacts/{artifact_id}/crm-change/apply" not in route_paths
    assert "/api/v1/artifacts/{artifact_id}/crm-batch-change/apply" not in route_paths
    assert "/api/v1/artifacts/{artifact_id}/custom-field/create" not in route_paths
    assert "/api/v1/artifacts/{artifact_id}/review/discard" not in route_paths

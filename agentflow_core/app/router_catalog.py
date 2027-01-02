"""Explicit HTTP router catalog: every built-in router and the order ASGI mounts it in."""

# Endpoint modules split out of ``execution`` that register routes on the shared
# ``execution_router`` / ``internal_execution_router`` objects via decorators.
# Imported for their registration side effects so the routers carry every route.
from agentflow_core.app.endpoints import (  # noqa: F401
    conversation_compression as _conversation_compression,
    direct_runs as _direct_runs,
    internal_evals as _internal_evals,
)
from agentflow_core.app.endpoints.admin import router as admin_router
from agentflow_core.app.endpoints.admin_scopes import (
    router as admin_scopes_router,
    runtime_router as scopes_runtime_router,
)
from agentflow_core.app.endpoints.agent_context import router as agent_context_router
from agentflow_core.app.endpoints.agent_lab import router as agent_lab_router
from agentflow_core.app.endpoints.agent_lab_comparisons import router as agent_lab_comparisons_router
from agentflow_core.app.endpoints.agent_lab_datasets import (
    conversation_router as conversation_dataset_questions_router,
    router as agent_lab_datasets_router,
)
from agentflow_core.app.endpoints.agent_lab_evaluations import router as agent_lab_evaluations_router
from agentflow_core.app.endpoints.agent_lab_post_promotion import router as agent_lab_post_promotion_router
from agentflow_core.app.endpoints.agent_lab_source_changes import router as agent_lab_source_changes_router
from agentflow_core.app.endpoints.agent_mcp_exposure import router as agent_mcp_exposure_router
from agentflow_core.app.endpoints.agent_portability import router as agent_portability_router
from agentflow_core.app.endpoints.agent_versions import router as agent_versions_router
from agentflow_core.app.endpoints.agents import router as agents_router
from agentflow_core.app.endpoints.approval import router as approval_router
from agentflow_core.app.endpoints.artifact_type_versions import router as artifact_type_versions_router
from agentflow_core.app.endpoints.artifact_types import router as artifact_types_router
from agentflow_core.app.endpoints.artifact_views import router as artifact_views_router
from agentflow_core.app.endpoints.artifacts import router as artifacts_router
from agentflow_core.app.endpoints.attachments import (
    router as attachments_router,
    universal_router as universal_attachments_router,
)
from agentflow_core.app.endpoints.batches import router as batches_router
from agentflow_core.app.endpoints.brand_profile import router as brand_profile_router
from agentflow_core.app.endpoints.budget import router as budget_router
from agentflow_core.app.endpoints.cache_reports import router as cache_reports_router
from agentflow_core.app.endpoints.cancellation import router as cancellation_router
from agentflow_core.app.endpoints.catalog_origins import router as catalog_origins_router
from agentflow_core.app.endpoints.connections import (
    oauth_callback_router as connections_oauth_callback_router,
    router as connections_router,
)
from agentflow_core.app.endpoints.conversation_topics import router as conversation_topics_router
from agentflow_core.app.endpoints.conversations import router as conversations_router
from agentflow_core.app.endpoints.decision_requests import router as decision_requests_router
from agentflow_core.app.endpoints.delegation_events import router as delegation_events_router
from agentflow_core.app.endpoints.document_viewer import router as document_viewer_router
from agentflow_core.app.endpoints.evals import router as evals_router
from agentflow_core.app.endpoints.evaluation_configurations import router as evaluation_configurations_router
from agentflow_core.app.endpoints.execution import (
    internal_router as internal_execution_router,
    router as execution_router,
)
from agentflow_core.app.endpoints.files import router as files_router
from agentflow_core.app.endpoints.goal_continuations import router as goal_continuations_internal_router
from agentflow_core.app.endpoints.guardrails import router as guardrails_router
from agentflow_core.app.endpoints.icons import router as icons_router
from agentflow_core.app.endpoints.integration_action_completion import router as integration_action_completion_router
from agentflow_core.app.endpoints.integration_actions import router as integration_actions_router
from agentflow_core.app.endpoints.integration_assignments import router as integration_assignments_router
from agentflow_core.app.endpoints.integrations import router as integrations_router
from agentflow_core.app.endpoints.knowledge_bases import router as knowledge_bases_router
from agentflow_core.app.endpoints.knowledge_bases_catalog import router as knowledge_bases_catalog_router
from agentflow_core.app.endpoints.llm import internal_router as llm_internal_router, router as llm_router
from agentflow_core.app.endpoints.llm_decisions import router as decisions_router
from agentflow_core.app.endpoints.manifests import router as manifests_router
from agentflow_core.app.endpoints.mcp_catalog_review import router as mcp_catalog_review_router
from agentflow_core.app.endpoints.mcp_connections import router as mcp_connections_router
from agentflow_core.app.endpoints.mcp_onboarding import router as mcp_onboarding_router
from agentflow_core.app.endpoints.mcp_servers import (
    oauth_callback_router as mcp_oauth_callback_router,
    router as mcp_servers_router,
)
from agentflow_core.app.endpoints.member_access import router as member_access_router
from agentflow_core.app.endpoints.memory import router as memory_router
from agentflow_core.app.endpoints.mention_types import router as mention_types_router
from agentflow_core.app.endpoints.meta import router as meta_router
from agentflow_core.app.endpoints.outbox_operations import router as outbox_operations_router
from agentflow_core.app.endpoints.prompt_block_versions import router as prompt_block_versions_router
from agentflow_core.app.endpoints.prompt_blocks import router as prompt_blocks_router
from agentflow_core.app.endpoints.prompts import router as prompts_router
from agentflow_core.app.endpoints.questions import router as questions_router
from agentflow_core.app.endpoints.resource_drafts import router as resource_drafts_router
from agentflow_core.app.endpoints.runs import router as runs_router
from agentflow_core.app.endpoints.runtime_auth import router as runtime_auth_router
from agentflow_core.app.endpoints.scheduled_jobs import router as scheduled_jobs_internal_router
from agentflow_core.app.endpoints.scope_management import router as scope_management_router
from agentflow_core.app.endpoints.settings import router as settings_router
from agentflow_core.app.endpoints.skill_draft_preview import router as skill_draft_preview_router
from agentflow_core.app.endpoints.skills import router as skills_router
from agentflow_core.app.endpoints.slack_admin import router as slack_admin_router
from agentflow_core.app.endpoints.slack_events import router as slack_events_router
from agentflow_core.app.endpoints.slack_user_links import router as slack_user_links_router
from agentflow_core.app.endpoints.teams import router as teams_router
from agentflow_core.app.endpoints.tenant_provisioning import (
    internal_router as tenant_provisioning_internal_router,
    router as tenant_provisioning_router,
)
from agentflow_core.app.endpoints.tenant_settings import router as tenant_settings_router
from agentflow_core.app.endpoints.tool_draft_preview import router as tool_draft_preview_router
from agentflow_core.app.endpoints.tool_versions import router as tool_versions_router
from agentflow_core.app.endpoints.toolkits import router as toolkits_router
from agentflow_core.app.endpoints.tools import router as tools_router
from agentflow_core.app.endpoints.usage import router as usage_router
from agentflow_core.app.endpoints.wiki import router as wiki_router

# Customer-facing routers mount under /api/v1. Internal routers keep fixed
# paths for M2M callers; / /health /ready stay at root for ALB probes.
V1_ROUTERS = (
    resource_drafts_router,
    icons_router,
    admin_router,
    admin_scopes_router,
    scope_management_router,
    scopes_runtime_router,
    guardrails_router,
    agent_lab_router,
    agents_router,
    agent_versions_router,
    agent_portability_router,
    agent_lab_evaluations_router,
    agent_lab_post_promotion_router,
    agent_lab_comparisons_router,
    agent_lab_datasets_router,
    agent_lab_source_changes_router,
    conversation_dataset_questions_router,
    agent_mcp_exposure_router,
    approval_router,
    artifact_types_router,
    artifacts_router,
    artifact_views_router,
    attachments_router,
    batches_router,
    brand_profile_router,
    budget_router,
    cancellation_router,
    catalog_origins_router,
    delegation_events_router,
    runs_router,
    conversations_router,
    document_viewer_router,
    evals_router,
    evaluation_configurations_router,
    execution_router,
    files_router,
    integrations_router,
    knowledge_bases_catalog_router,
    knowledge_bases_router,
    llm_router,
    decision_requests_router,
    decisions_router,
    manifests_router,
    agent_context_router,
    connections_oauth_callback_router,
    connections_router,
    mcp_oauth_callback_router,
    integration_actions_router,
    integration_action_completion_router,
    integration_assignments_router,
    mcp_servers_router,
    mcp_connections_router,
    mcp_catalog_review_router,
    mcp_onboarding_router,
    memory_router,
    mention_types_router,
    meta_router,
    prompt_blocks_router,
    prompt_block_versions_router,
    prompts_router,
    questions_router,
    member_access_router,
    runtime_auth_router,
    settings_router,
    skills_router,
    slack_admin_router,
    slack_events_router,
    teams_router,
    slack_user_links_router,
    tenant_provisioning_router,
    tenant_settings_router,
    conversation_topics_router,
    toolkits_router,
    tools_router,
    tool_draft_preview_router,
    skill_draft_preview_router,
    tool_versions_router,
    artifact_type_versions_router,
    universal_attachments_router,
    cache_reports_router,
    usage_router,
    wiki_router,
)

INTERNAL_ROUTERS = (
    outbox_operations_router,
    tenant_provisioning_internal_router,
    goal_continuations_internal_router,
    internal_execution_router,
    llm_internal_router,
    scheduled_jobs_internal_router,
)

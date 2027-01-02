"""The registered error codes every AgentFlow API error carries (ERR-1, C25).

Each member is ``(value, owner, description)``: the value is the stable top-level ``code`` clients branch on, the owner
is the one area that defines its meaning, and the description says when it is returned. Values never change once
released; add a member instead. Extensions register their own namespaced codes with ``define_error_code``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum, auto

from agentflow_core.extension_error_codes import is_registered_extension_code, registered_extension_codes


class ErrorCode(StrEnum):
    """Core error codes. Generated from the codes on the wire; edit by hand from now on."""

    owner: str
    description: str

    def __new__(cls, value: str, owner: str, description: str) -> ErrorCode:
        member = str.__new__(cls, value)
        member._value_ = value
        member.owner = owner
        member.description = description
        return member

    DISCOVERY_SIGNED_OUT = auto(), "auth", "Sign in to discover available tenants or scopes."
    DISCOVERY_NO_ACCESS = auto(), "auth", "Access to the selected tenant is denied."
    DISCOVERY_NOT_SUPPORTED = auto(), "auth", "This installation does not support this discovery operation."
    DISCOVERY_UNAVAILABLE = auto(), "auth", "The access directory is temporarily unavailable."
    ACCEPTED_INPUT_CHANGED = (
        "accepted_input_changed",
        "conversations",
        "A failed-turn retry must repeat the failed turn's request unchanged.",
    )
    AGENT_ALWAYS_AVAILABLE = "agent_always_available", "agents", "Example message: ... is always available."
    AGENT_CONFLICT = "agent_conflict", "agents", "The agent change conflicts with the agent's current state."
    AGENT_CONFIGURATION_FORBIDDEN = "agent_configuration_forbidden", "agents", "Only its creator or an admin edits it."
    AGENT_CYCLE = "agent_cycle", "agents", "The change would make an agent delegate to itself through its sub-agents."
    AGENT_EXPORT_UNSUPPORTED = (
        "agent_export_unsupported",
        "agents",
        "Example message: Code-defined agents must be installed from their package.",
    )
    AGENT_IMPORT_INVALID = auto(), "agents", "Example message: Portable agent settings cannot contain sensitive values."
    AGENT_INVALID = "agent_invalid", "agents", "The agent definition is invalid."
    AGENT_LAB_REAUTHORIZATION_REQUIRED = (
        "agent_lab_reauthorization_required",
        "agent_lab",
        "Example message: This saved run needs an active sign-in. Use Retry to authorize it.",
    )
    AGENT_LAB_RECOMMENDATION_IN_PROGRESS = (
        "agent_lab_recommendation_in_progress",
        "agent_lab",
        "Example message: Recommendations are already being generated.",
    )
    AGENT_NOT_ASSIGNABLE = "agent_not_assignable", "agents", "The agent cannot be assigned here."
    AGENT_NOT_FOUND = "agent_not_found", "core", "A referenced agent does not exist or is not visible to the caller."
    AGENT_PROMPT_SNAPSHOT_MISSING = (
        "agent_prompt_snapshot_missing",
        "prompts",
        "Example message: This agent has no persisted prompt snapshot. Tenant bootstrap must repair it.",
    )
    AGENT_REGISTRY_UNAVAILABLE = "agent_registry_unavailable", "core", "The agent registry could not be loaded."
    AGENT_REVISION_CONFLICT = auto(), "agents", "Example message: The agent changed. Reload before saving."
    AGENT_SYSTEM_READONLY = auto(), "agents", "Example message: Code-defined agent '...' cannot be deleted."
    AGENT_UNAVAILABLE = auto(), "agents", "Example message: Agent '...' is not available in this workspace."
    AGENT_VERSION_INCOMPATIBLE = (
        "agent_version_incompatible",
        "agents",
        "Example message: The historical definition no longer satisfies current agent rules.",
    )
    AGENT_VERSION_INVALID = auto(), "agents", "Example message: The retained agent model settings are invalid."
    AGENT_VERSION_NOT_FOUND = auto(), "agents", "Example message: No stored agent definition for revision ...."
    ALREADY_PROCESSED = "already_processed", "conversations", "The request was already processed; its result stands."
    APPROVAL_STATISTICS_UNAVAILABLE = auto(), "tools", "Approval statistics cannot be read right now."
    ARTIFACT_TYPE_ASSIGNMENT_CONFLICT = (
        "artifact_type_assignment_conflict",
        "artifacts",
        "The artifact type assignment conflicts with an existing assignment.",
    )
    ARTIFACT_TYPE_AUTHORING_DETAILS_INVALID = auto(), "artifacts", "The artifact type's authoring details are invalid."
    ARTIFACT_TYPE_DRAFT_INVALID = "artifact_type_draft_invalid", "artifacts", "The artifact type draft is invalid."
    ARTIFACT_TYPE_DRAFT_NOT_FOUND = auto(), "artifacts", "Example message: Artifact draft not found."
    ARTIFACT_TYPE_INVALID = "artifact_type_invalid", "artifacts", "The artifact type definition is invalid."
    ARTIFACT_TYPE_NAME_TAKEN = auto(), "artifacts", "Example message: Artifact type '...' already exists."
    ARTIFACT_TYPE_NOT_EDITABLE = (
        "artifact_type_not_editable",
        "artifacts",
        "The artifact type is built in or owned elsewhere and cannot be edited.",
    )
    ARTIFACT_TYPE_NOT_FOUND = "artifact_type_not_found", "artifacts", "Example message: Artifact type '...' not found."
    ARTIFACT_TYPE_NOT_PORTABLE = (
        "artifact_type_not_portable",
        "artifacts",
        "Example message: Only authored tag and A2MDX definitions can be exported.",
    )
    ARTIFACT_TYPE_REVISION_CONFLICT = (
        "artifact_type_revision_conflict",
        "artifacts",
        "Example message: The artifact type changed. Reload before saving.",
    )
    ARTIFACT_TYPE_UNAVAILABLE = (
        "artifact_type_unavailable",
        "artifacts",
        "Example message: Artifact type '...' is unavailable and cannot be assigned to an agent.",
    )
    ARTIFACT_TYPE_VERSION_INCOMPATIBLE = (
        "artifact_type_version_incompatible",
        "artifacts",
        "Example message: Historical section-based renderers cannot be restored; keep the migrated A2MDX definition.",
    )
    ARTIFACT_TYPE_VERSION_INVALID = auto(), "artifacts", "Example message: The retained artifact definition is invalid."
    ARTIFACT_TYPE_VERSION_NOT_FOUND = (
        "artifact_type_version_not_found",
        "artifacts",
        "Example message: No stored artifact definition for revision ....",
    )
    ATTACHMENT_NOT_FOUND = "attachment_not_found", "documents", "Example message: Attachment not found: ..."
    AUTHENTICATION_REQUIRED = "authentication_required", "core", "The request needs valid credentials."
    BAD_REQUEST = "bad_request", "core", "The request is malformed or not allowed in the current state."
    BRAND_UNAVAILABLE = auto(), "attachments", "Example message: Website autofill is unavailable in this installation."
    BUDGET_ENFORCEMENT_UNAVAILABLE = auto(), "budget", "Budget enforcement is unavailable, so no model request may run."
    BUDGET_LIMIT_REACHED = "budget_limit_reached", "core", "The workspace's monthly LLM budget is reached."
    CATALOG_DRAFT_CONFLICT = "catalog_draft_conflict", "skills", "The catalog draft changed since it was read."
    CATALOG_DRAFT_INVALID = "catalog_draft_invalid", "catalog", "Example message: The draft definition is invalid."
    CATALOG_ORIGIN_FORBIDDEN = "catalog_origin_forbidden", "catalog", "The caller may not use this catalog origin."
    CATALOG_ORIGIN_NOT_RECORDED = auto(), "catalog", "Example message: Creation details were not recorded."
    CATALOG_ORIGIN_OWNER_INVALID = (
        "catalog_origin_owner_invalid",
        "catalog",
        "Example message: Only prompt block origins accept an owning agent.",
    )
    CATALOG_OWNERSHIP_ACTIVATION_UNAVAILABLE = auto(), "catalog", "Catalog ownership activation is unavailable."
    CATALOG_OWNERSHIP_INACTIVE = auto(), "catalog", "Catalog ownership is not active for this resource."
    CATALOG_RESOURCE_NOT_FOUND = "catalog_resource_not_found", "catalog", "Example message: Catalog resource not found."
    CATALOG_SCOPE_INVALID = "catalog_scope_invalid", "catalog", "Example message: The resource scope is unavailable."
    CATALOG_SCOPE_UNAVAILABLE = auto(), "agents", "Example message: The resource scope provider is unavailable."
    CONFLICT = "conflict", "core", "The request conflicts with the current state of the resource."
    CONNECTION_COMPLETION_URL_INVALID = auto(), "integrations", "Example message: completion_url must use https."
    CONNECTION_NOT_FOUND = "connection_not_found", "integrations", "Example message: Connection not found."
    CONNECTION_OAUTH_FAILED = (
        "connection_oauth_failed",
        "integrations",
        "Example message: The connection could not be completed. Start connecting again.",
    )
    CONNECTION_OAUTH_FORBIDDEN = auto(), "integrations", "The caller may not start OAuth for this connection."
    CONNECTION_OAUTH_NOT_CONFIGURED = auto(), "integrations", "OAuth is not configured for this connection."
    CONVERSATION_AGENT_MISMATCH = auto(), "conversations", "The conversation belongs to a different agent."
    CONVERSATION_NOT_FOUND = auto(), "knowledge_bases", "Example message: Conversation '...' not found."
    CONVERSATION_SEQ_RESERVATION_EXHAUSTED = (
        "conversation_seq_reservation_exhausted",
        "conversations",
        "The conversation could not reserve event sequence numbers; retry the turn.",
    )
    DATABASE_BUSY = "database_busy", "core", "Database capacity is temporarily exhausted; retry shortly."
    DOCUMENT_CITATION_INVALID = "document_citation_invalid", "documents", "Example message: Invalid cited line range."
    DOCUMENT_CITATION_STORAGE_UNAVAILABLE = (
        "document_citation_storage_unavailable",
        "documents",
        "The cited document or attachment revision could not be read.",
    )
    DOCUMENT_CITATION_UNAVAILABLE = auto(), "documents", "The cited document revision is unavailable."
    DOCUMENT_NOT_FOUND = "document_not_found", "documents", "Example message: Document '...' not found."
    DOCUMENT_NOT_UTF8 = (
        "document_not_utf8",
        "documents",
        "Example message: Original file is not valid UTF-8 text. Download the original to view it.",
    )
    DOCUMENT_QUERY_INVALID = "document_query_invalid", "documents", "Example message: ... is required."
    DUPLICATE_IN_FLIGHT = "duplicate_in_flight", "conversations", "The same request is already being processed."
    EVAL_AGENT_CONFIGURATION_CHANGED = (auto(), "evals", "The evaluated agent changed after the run captured it.")
    EVAL_CANDIDATE_NOT_FOUND = "eval_candidate_not_found", "evals", "The run has no candidate at that position."
    EVAL_CANDIDATE_SETTINGS_INVALID = (auto(), "evals", "The run candidate's settings cannot run together.")
    EVAL_CANDIDATE_SETUP_NOT_SAVEABLE = (auto(), "evals", "A candidate's setup cannot be saved as it ran.")
    GONE = (
        "http_410",
        "core",
        "The resource existed but is no longer available. Transitional: the value is the code HTTP 410 always sent.",
    )
    GUARDRAIL_BUILT_IN = "guardrail_built_in", "guardrails", "Built-in guardrails cannot be changed."
    GUARDRAIL_INVALID = "guardrail_invalid", "guardrails", "The guardrail definition is invalid."
    GUARDRAIL_NOT_FOUND = "guardrail_not_found", "guardrails", "Example message: Guardrail '...' not found."
    GUARDRAIL_UNAVAILABLE = "guardrail_unavailable", "guardrails", "The guardrail cannot be evaluated right now."
    ICON_FILE_INVALID = "icon_file_invalid", "icons", "The uploaded icon file is invalid."
    ICON_IN_USE = "icon_in_use", "icons", "Example message: This icon is still used by an object or saved history."
    ICON_LIBRARY_FULL = "icon_library_full", "icons", "Example message: A tenant can upload at most ... icons."
    ICON_NOT_FOUND = "icon_not_found", "icons", "Example message: This icon is unavailable."
    ICON_UNAVAILABLE = "icon_unavailable", "icons", "The icon is not in this tenant's library."
    INTEGRATION_ACTION_CONFLICT = auto(), "integrations", "The integration action conflicts with its current state."
    INTEGRATION_ACTION_FORBIDDEN = (
        "integration_action_forbidden",
        "integrations",
        "Example message: Integration actions require a signed-in member.",
    )
    INTEGRATION_ACTION_INVALID = auto(), "integrations", "The integration action request is invalid."
    INTEGRATION_ACTION_NOT_FOUND = auto(), "integrations", "Example message: Integration action request was not found."
    INTEGRATION_ASSIGNMENT_INVALID = auto(), "integrations", "The integration assignment is invalid."
    INTEGRATION_DISCOVERY_FAILED = auto(), "integrations", "Discovering the integration's capabilities failed."
    INTEGRATION_DISCOVERY_REQUIRED = auto(), "integrations", "Run discovery for the integration first."
    INTEGRATION_ENTRY_INVALID = auto(), "integrations", "The integration directory entry is invalid."
    INTEGRATION_HEALTH_CHECK_FAILED = (
        "integration_health_check_failed",
        "integrations",
        "Example message: The integration is still unavailable. Retry later.",
    )
    INTEGRATION_CACHE_INVALIDATION_FAILED = (
        auto(),
        "integrations",
        "The integration mutation committed but cache invalidation failed.",
    )
    INTEGRATION_CATALOG_INSTALL_UNSUPPORTED = (
        auto(),
        "integrations",
        "The integration must be configured through its credential or OAuth endpoints.",
    )
    INTEGRATION_CODE_MANAGED = (
        auto(),
        "integrations",
        "The first-party integration definition and operations are code-managed.",
    )
    INTEGRATION_CREDENTIALS_INVALID = (
        auto(),
        "integrations",
        "The integration credentials do not satisfy the provider's field requirements.",
    )
    INTEGRATION_CREDENTIAL_UPDATE_UNSUPPORTED = (
        auto(),
        "integrations",
        "The integration does not support credential updates through this endpoint.",
    )
    INTEGRATION_DEFINITION_INVALID = (auto(), "integrations", "The custom API integration definition is invalid.")
    INTEGRATION_DELETE_INVALID = (
        auto(),
        "integrations",
        "The custom integration cannot be deleted with the supplied request.",
    )
    INTEGRATION_INSTALL_INVALID = (auto(), "integrations", "The integration installation request is invalid.")
    INTEGRATION_INSTALL_UNAVAILABLE = auto(), "integrations", "The integration is unavailable for catalog installation."
    INTEGRATION_NAME_TAKEN = (
        auto(),
        "integrations",
        "An integration with this slug or generated tool name already exists.",
    )
    INTEGRATION_OPERATIONS_INVALID = (auto(), "integrations", "The custom integration operations are invalid.")
    INTEGRATION_REQUEST_INVALID = (
        auto(),
        "integrations",
        "The integration request body has an invalid JSON shape or unsupported fields.",
    )
    INTEGRATION_REVISION_CONFLICT = (auto(), "integrations", "The integration definition changed since it was read.")
    INTEGRATION_SAVED_CONNECTION_REQUIRED = (
        auto(),
        "integrations",
        "The integration test requires its saved connection and cannot accept supplied credentials.",
    )
    INTEGRATION_STATUS_UNAVAILABLE = (auto(), "integrations", "The integration status could not be resolved.")
    INTEGRATION_TEST_INVALID = (auto(), "integrations", "The integration connection test request is invalid.")
    INTEGRATION_TEST_UNSUPPORTED = (auto(), "integrations", "The integration does not support connection tests.")
    NATIVE_INSTALL_NOT_STARTED = (
        auto(),
        "integrations",
        "The install was not started because its audit record could not be written.",
    )
    NATIVE_INSTALL_UNCONFIRMED = (
        auto(),
        "integrations",
        "Installation may have completed; refresh status before starting another install.",
    )

    INTEGRATION_NOT_FOUND = "integration_not_found", "integrations", "Example message: Integration was not found."
    INTEGRATION_NOT_INSTALLED = (
        "integration_not_installed",
        "integrations",
        "Example message: Ask a workspace admin to install this integration first.",
    )
    INTEGRATION_TOPIC_CURATED = auto(), "integrations", "Example message: Catalog integration topics are curated."
    INVALID_DOCUMENT_CURSOR = (
        "invalid_document_cursor",
        "knowledge_bases",
        "Example message: Use the exact next-page cursor returned by this endpoint.",
    )
    EVALUATION_ATTEMPT_NOT_FOUND = (auto(), "agent_lab", "The requested evaluation candidate attempt does not exist.")

    INVALID_EVAL_ENVIRONMENT = "invalid_eval_environment", "evals", "A question set names an unknown eval environment."
    INVALID_IDEMPOTENCY_KEY = (
        "invalid_idempotency_key",
        "evals",
        "The Idempotency-Key header is malformed, for example with surrounding whitespace.",
    )
    INVALID_LISTING_CURSOR = (
        "invalid_listing_cursor",
        "core",
        "A listing cursor is malformed or was issued for another listing, filter set or caller.",
    )
    LISTING_OFFSET_WITH_CURSOR = (
        "listing_offset_with_cursor",
        "core",
        "A listing request sent both the deprecated offset and a cursor; page with the cursor alone.",
    )
    INVALID_SOURCE_CURSOR = "invalid_source_cursor", "knowledge_bases", "Example message: Use an exact cursor."
    INVALID_SOURCE_ID = "invalid_source_id", "knowledge_bases", "Example message: Use the exact source identifier."
    INVALID_SOURCE_REPLACEMENT = auto(), "knowledge_bases", "Example message: Choose exactly one replacement file."
    INVALID_WIKI_REQUEST = "invalid_wiki_request", "wiki", "The wiki request is invalid."
    KB_DELETION_NOT_FOUND = "kb_deletion_not_found", "knowledge_bases", "Example message: KB deletion was not found."
    KB_SOURCE_OBJECT_TOO_LARGE = auto(), "documents", "Example message: Original file exceeds the ...MB read limit."
    KB_SOURCE_OBJECT_UNAVAILABLE = (
        "kb_source_object_unavailable",
        "documents",
        "Example message: The document source is unavailable. Refresh or re-ingest the knowledge base.",
    )
    KB_SOURCE_STORE_UNAVAILABLE = (
        "kb_source_store_unavailable",
        "documents",
        "Example message: Document storage is temporarily unavailable. Try again later.",
    )
    KNOWLEDGE_BASE_ASSIGNMENT_CONFLICT = (
        "knowledge_base_assignment_conflict",
        "knowledge_bases",
        "The knowledge base assignment conflicts with an existing assignment.",
    )
    KNOWLEDGE_BASE_CHANGED = (
        "knowledge_base_changed",
        "knowledge_bases",
        "Example message: This knowledge base changed while your update was being saved. Reload it and try again.",
    )
    KNOWLEDGE_BASE_CHUNK_NOT_FOUND = (
        "knowledge_base_chunk_not_found",
        "knowledge_bases",
        "Example message: Chunk '...' not found in knowledge base '...'.",
    )
    KNOWLEDGE_BASE_IMAGE_TEXT_UNSUPPORTED = (
        "knowledge_base_image_text_unsupported",
        "knowledge_bases",
        "Example message: Image processing settings require a file knowledge base.",
    )
    KNOWLEDGE_BASE_MODEL_NOT_ALLOWED = (
        "knowledge_base_model_not_allowed",
        "knowledge_bases",
        "The embedding model is not allowed for this knowledge base.",
    )
    KNOWLEDGE_BASE_NOT_FILE_BACKED = (
        "knowledge_base_not_file_backed",
        "knowledge_bases",
        "Example message: File updates require a file-backed PostgreSQL knowledge base.",
    )
    KNOWLEDGE_BASE_NOT_FOUND = (
        "knowledge_base_not_found",
        "knowledge_bases",
        "The knowledge base does not exist or the caller may not reach it; the response never says which.",
    )
    KNOWLEDGE_BASE_QUARANTINED = (
        "knowledge_base_quarantined",
        "knowledge_bases",
        "Example message: Knowledge base is quarantined and requires reviewed ownership recovery before enablement.",
    )
    KNOWLEDGE_BASE_REQUIRED_TOOL_CONFLICT = (
        "knowledge_base_required_tool_conflict",
        "knowledge_bases",
        "A tool that requires this knowledge base still uses it.",
    )
    KNOWLEDGE_BASE_SCOPE_INVALID = (
        "knowledge_base_scope_invalid",
        "knowledge_bases",
        "Example message: Knowledge-base ownership scope is unavailable.",
    )
    KNOWLEDGE_BASE_SCOPE_UNAVAILABLE = (
        "knowledge_base_scope_unavailable",
        "knowledge_bases",
        "Example message: Knowledge-base ownership validation is temporarily unavailable.",
    )
    KNOWLEDGE_BASE_SEARCH_FAILED = auto(), "knowledge_bases", "The knowledge base search failed."
    KNOWLEDGE_BASE_SEARCH_INVALID = auto(), "knowledge_bases", "The knowledge base search request is invalid."
    KNOWLEDGE_BASE_SEARCH_TIMEOUT = auto(), "knowledge_bases", "Example message: Knowledge base search timed out."
    KNOWLEDGE_BASE_SOURCES_TOO_LARGE = (
        "knowledge_base_sources_too_large",
        "knowledge_bases",
        "Example message: Selected files exceed the 100 MiB draft limit.",
    )
    KNOWLEDGE_BASE_UNAVAILABLE = (
        "knowledge_base_unavailable",
        "knowledge_bases",
        "Example message: Knowledge base '...' is unavailable and cannot be assigned to an agent.",
    )
    KNOWLEDGE_BASE_ANIMATION_INVALID = (auto(), "knowledge_bases", "The knowledge-base animation type is unsupported.")
    KNOWLEDGE_BASE_ARCHIVE_EMPTY = (auto(), "knowledge_bases", "The uploaded knowledge-base archive is empty.")
    KNOWLEDGE_BASE_ARCHIVE_INVALID = (
        auto(),
        "knowledge_bases",
        "The uploaded knowledge-base archive is invalid or unsupported.",
    )
    KNOWLEDGE_BASE_ARCHIVE_TOO_LARGE = (
        auto(),
        "knowledge_bases",
        "The uploaded knowledge-base archive exceeds the size limit.",
    )
    KNOWLEDGE_BASE_CHUNKING_STRATEGY_INVALID = (
        auto(),
        "knowledge_bases",
        "The knowledge-base chunking strategy is unsupported.",
    )
    KNOWLEDGE_BASE_CHUNK_OVERLAP_INVALID = (
        auto(),
        "knowledge_bases",
        "The requested chunk overlap is invalid for the selected chunk size.",
    )
    KNOWLEDGE_BASE_CHUNK_SIZE_INVALID = (
        auto(),
        "knowledge_bases",
        "The requested chunk size is outside the supported range.",
    )
    KNOWLEDGE_BASE_CRAWL_DELAY_INVALID = (
        auto(),
        "knowledge_bases",
        "The requested website crawl delay is outside the supported range.",
    )
    KNOWLEDGE_BASE_CRAWL_DEPTH_INVALID = (
        auto(),
        "knowledge_bases",
        "The requested website crawl depth is outside the supported range.",
    )
    KNOWLEDGE_BASE_CRAWL_PAGES_INVALID = (
        auto(),
        "knowledge_bases",
        "The requested website page count is outside the supported range.",
    )
    KNOWLEDGE_BASE_CREATE_FAILED = (auto(), "knowledge_bases", "The knowledge base could not be created.")
    KNOWLEDGE_BASE_CREATE_INVALID = (auto(), "knowledge_bases", "The knowledge-base creation request is invalid.")
    KNOWLEDGE_BASE_CREATION_BUDGET_UNAVAILABLE = (
        auto(),
        "knowledge_bases",
        "The trusted budget context for knowledge-base creation is unavailable.",
    )
    KNOWLEDGE_BASE_DESCRIPTION_TOO_LONG = (
        auto(),
        "knowledge_bases",
        "The knowledge-base description exceeds the size limit.",
    )
    KNOWLEDGE_BASE_EMBEDDING_MODEL_INVALID = (auto(), "knowledge_bases", "The requested embedding model is invalid.")
    KNOWLEDGE_BASE_FIELD_WEIGHTS_INVALID = (
        auto(),
        "knowledge_bases",
        "Knowledge-base field weights must map fields to numbers between zero and one.",
    )
    KNOWLEDGE_BASE_FILES_REQUIRED = (
        auto(),
        "knowledge_bases",
        "Knowledge-base creation requires at least one uploaded file.",
    )
    KNOWLEDGE_BASE_FILE_PATTERNS_INVALID = (
        auto(),
        "knowledge_bases",
        "The knowledge-base file patterns must be a bounded list of unique nonempty strings.",
    )
    KNOWLEDGE_BASE_ICON_INVALID = (auto(), "knowledge_bases", "The knowledge-base icon is unsupported.")
    KNOWLEDGE_BASE_METADATA_INVALID = (
        auto(),
        "knowledge_bases",
        "Knowledge-base metadata must be an object without reserved ownership keys.",
    )
    KNOWLEDGE_BASE_NAME_INVALID = (
        auto(),
        "knowledge_bases",
        "The knowledge-base name is empty, too long or contains unsafe characters.",
    )
    KNOWLEDGE_BASE_NAME_TAKEN = (auto(), "knowledge_bases", "The knowledge-base name is already in use.")
    KNOWLEDGE_BASE_PREVIEW_FILES_REQUIRED = (
        auto(),
        "knowledge_bases",
        "Knowledge-base preview requires at least one valid uploaded file.",
    )
    KNOWLEDGE_BASE_SETTINGS_INVALID = (auto(), "knowledge_bases", "The knowledge-base settings are invalid.")
    KNOWLEDGE_BASE_SETTINGS_JSON_INVALID = (
        auto(),
        "knowledge_bases",
        "A knowledge-base settings field contains invalid JSON.",
    )
    KNOWLEDGE_BASE_UPLOAD_READ_FAILED = (
        auto(),
        "knowledge_bases",
        "The uploaded knowledge-base file or archive could not be read.",
    )
    KNOWLEDGE_BASE_URL_INVALID = (auto(), "knowledge_bases", "The knowledge-base website URL is invalid or unsafe.")
    KNOWLEDGE_BASE_URL_REQUIRED = (auto(), "knowledge_bases", "The knowledge-base website URL is required.")
    KNOWLEDGE_BASE_VECTOR_STORE_UNSUPPORTED = (
        auto(),
        "knowledge_bases",
        "The requested knowledge-base vector store is unsupported.",
    )
    KNOWLEDGE_BASE_WEBSITE_CRAWL_FAILED = (
        auto(),
        "knowledge_bases",
        "The website could not be crawled or returned no readable pages.",
    )

    KNOWLEDGE_BASE_UPLOAD_INVALID = "knowledge_base_upload_invalid", "core", "The knowledge base upload was rejected."
    KNOWLEDGE_BASE_URL_NOT_ALLOWED = (
        "knowledge_base_url_not_allowed",
        "knowledge_bases",
        "The source URL is not allowed for knowledge base ingestion.",
    )
    KNOWLEDGE_BASE_VECTOR_FIELD_INVALID = (
        "knowledge_base_vector_field_invalid",
        "knowledge_bases",
        "Example message: ... may only name the vector fields ....",
    )
    KNOWLEDGE_BASES_UNAVAILABLE = (
        "knowledge_bases_unavailable",
        "knowledge_bases",
        "Example message: One or more selected knowledge bases are unavailable.",
    )
    LLM_DEFAULT_MODEL_INVALID = "llm_default_model_invalid", "llm", "The default model setting is invalid."
    LLM_RATE_LIMIT_EXCEEDED = "llm_rate_limit_exceeded", "llm", "The tenant or user LLM request rate limit was reached."
    MCP_CATALOG_ENTRY_NOT_FOUND = auto(), "mcp", "Example message: MCP catalog entry '...' not found."
    MCP_CATALOG_REVIEW_CONFLICT = auto(), "mcp", "The MCP catalog review changed since it was read."
    MCP_CREDENTIAL_INVALID = "mcp_credential_invalid", "mcp", "The MCP credential is invalid."
    MCP_CREDENTIAL_NOT_FOUND = "mcp_credential_not_found", "mcp", "Example message: MCP credential '...' not found."
    MCP_DISCOVERY_FAILED = "mcp_discovery_failed", "mcp", "Discovering the MCP server's tools failed."
    MCP_OAUTH_COMPLETION_URL_INVALID = auto(), "mcp", "The MCP OAuth completion URL is invalid."
    MCP_OAUTH_FAILED = (
        "mcp_oauth_failed",
        "mcp",
        "Example message: The MCP OAuth connection could not be completed. Start the connection again.",
    )
    MCP_OAUTH_FLOW_NOT_FOUND = auto(), "mcp", "Example message: MCP OAuth flow not found or expired."
    MCP_OAUTH_FLOW_NOT_PENDING = "mcp_oauth_flow_not_pending", "mcp", "Example message: MCP OAuth flow is already ...."
    MCP_OAUTH_NOT_CONFIGURED = "mcp_oauth_not_configured", "mcp", "OAuth is not configured for this MCP server."
    MCP_OAUTH_TEMPORARILY_UNAVAILABLE = (
        "mcp_oauth_temporarily_unavailable",
        "mcp",
        (
            "Example message: The MCP OAuth provider or a service it needs is temporarily unavailable. "
            "Start the connection again in a moment."
        ),
    )
    MCP_PROBE_FAILED = "mcp_probe_failed", "mcp", "Probing the MCP server failed."
    MCP_PROBE_TIMEOUT = "mcp_probe_timeout", "mcp", "Example message: The MCP setup probe timed out."
    MCP_REAUTH_REQUIRED = auto(), "mcp", "The MCP OAuth grant is no longer valid; re-authorize the server."
    MCP_SERVER_INVALID = "mcp_server_invalid", "mcp", "The MCP server definition is invalid."
    MCP_SERVER_NAME_TAKEN = "mcp_server_name_taken", "mcp", "Example message: MCP server '...' already exists."
    MCP_SERVER_NOT_FOUND = "mcp_server_not_found", "mcp", "Example message: MCP server '...' not found."
    MCP_SERVER_NOT_OAUTH = "mcp_server_not_oauth", "mcp", "Example message: MCP server '...' does not use OAuth."
    MCP_SERVER_UNAVAILABLE = "mcp_server_unavailable", "mcp", "Example message: MCP server '...' is not available."
    MCP_TOOL_ALREADY_IMPORTED = auto(), "mcp", "Example message: MCP tool '...' is already imported."
    MCP_TOOL_IMPORT_INVALID = "mcp_tool_import_invalid", "mcp", "The MCP tool import request is invalid."
    MEMORY_CONFLICT = "memory_conflict", "memory", "The memory change conflicts with its current state."
    MEMORY_INVALID = "memory_invalid", "memory", "The memory request is invalid."
    MEMORY_NOT_FOUND = "memory_not_found", "memory", "Example message: Memory not found."
    MENTION_TYPE_INVALID = "mention_type_invalid", "mentions", "The mention type definition is invalid."
    MENTION_TYPE_NAME_TAKEN = auto(), "mentions", "Example message: Mention type '...' already exists."
    MENTION_TYPE_NOT_ASSIGNED = (
        "mention_type_not_assigned",
        "mentions",
        "Example message: Mention type '...' is not assigned to agent '...'.",
    )
    MENTION_TYPE_NOT_EDITABLE = (
        "mention_type_not_editable",
        "mentions",
        "The mention type is built in or owned elsewhere and cannot be edited.",
    )
    MENTION_TYPE_NOT_FOUND = "mention_type_not_found", "mentions", "Example message: Mention type '...' not found."
    MENTION_TYPE_SOURCE_UNAVAILABLE = auto(), "mentions", "The mention type's data source is unavailable."
    MENTION_TYPE_UNAVAILABLE = (
        "mention_type_unavailable",
        "mentions",
        "Example message: Mention type '...' is unavailable in this workspace.",
    )
    METHOD_NOT_ALLOWED = "method_not_allowed", "core", "The route does not accept this HTTP method."
    NOT_FOUND = "not_found", "core", "The requested resource does not exist or is not visible to the caller."
    PERMISSION_DENIED = "permission_denied", "core", "The caller is not allowed to perform this operation."
    EVALUATION_ACTIVE_GOAL_REQUIRED = (auto(), "evals", "The conversation has no agent-active goal to continue.")
    EVALUATION_CANCEL_CONFLICT = (auto(), "evals", "The evaluation run cannot be cancelled in its current state.")
    EVALUATION_COMPARISON_INCOMPLETE = (auto(), "evals", "The comparison must finish before selecting a configuration.")
    EVALUATION_CONFIG_ANSWERS_INCOMPLETE = (auto(), "evals", "The selected configuration must complete every question.")
    EVALUATION_CONFIG_INCONSISTENT = (auto(), "evals", "The selected answers have inconsistent configurations.")
    EVALUATION_CONFIG_INVALID = (auto(), "evals", "The evaluation configuration is invalid.")
    EVALUATION_CONFIG_VERDICTS_INCOMPLETE = (auto(), "evals", "Every selected answer must have a verdict.")
    EVALUATION_CONTINUATION_COUNT_INVALID = (
        auto(),
        "evals",
        "The evaluation turn requires exactly one active continuation.",
    )
    EVALUATION_CONTINUATION_TIMER_MISSING = auto(), "evals", "The active continuation has no matching persisted timer."
    EVALUATION_CONVERSATION_OWNER_MISMATCH = (
        auto(),
        "evals",
        "The evaluation conversation belongs to a different owner.",
    )
    EVALUATION_ENVIRONMENT_INVALID = (auto(), "evals", "The selected evaluation environment is not registered.")
    EVALUATION_ENVIRONMENT_REQUIRED = (
        auto(),
        "evals",
        "An internal evaluation goal turn requires an evaluation environment.",
    )
    EVALUATION_GOAL_START_INCOMPLETE = (auto(), "evals", "The seeded goal has no completed start driver run.")
    EVALUATION_GOAL_TIMER_UNAVAILABLE = (auto(), "evals", "The goal timer is not due or was claimed concurrently.")
    EVALUATION_GOAL_TURN_CONFLICT = (
        auto(),
        "evals",
        "The internal evaluation goal turn conflicts with the current goal state.",
    )
    EVALUATION_JUDGE_ATTEMPT_NOT_FOUND = (auto(), "evals", "The requested evaluation judge attempt does not exist.")
    EVALUATION_JUDGE_IDENTITY_INVALID = (auto(), "evals", "The evaluation judge has an invalid persisted identity.")
    EVALUATION_JUDGE_MODEL_INVALID = (auto(), "evals", "The evaluation judge has an invalid configured model.")
    EVALUATION_JUDGE_MODEL_UNAVAILABLE = (auto(), "evals", "The requested judge model cannot run for this tenant.")
    EVALUATION_JUDGE_REVIEW_CONFLICT = auto(), "evals", "The judge review conflicts with the current evaluation state."
    EVALUATION_JUDGE_REVIEW_NOT_FOUND = auto(), "evals", "The requested evaluation judge review target does not exist."
    EVALUATION_JUDGE_SETTINGS_CHANGED = (auto(), "evals", "Judge settings changed since the comparison.")
    EVALUATION_JUDGE_UNAVAILABLE = (auto(), "evals", "The evaluation judge agent is unavailable.")
    EVALUATION_LAB_REVIEW_REQUIRED = (auto(), "evals", "The agent draft must be reviewed in Lab before promotion.")
    EVALUATION_MODELS_UNAVAILABLE = (auto(), "evals", "The requested evaluation models cannot run for this tenant.")
    EVALUATION_QUESTION_NOT_FOUND = (auto(), "evals", "The requested evaluation question does not exist.")
    EVALUATION_QUESTION_SETS_DUPLICATED = (auto(), "evals", "The evaluation requires distinct question sets.")
    EVALUATION_QUESTION_SET_CONFLICT = (auto(), "evals", "The evaluation question set changed since it was read.")
    EVALUATION_QUESTION_SET_NOT_FOUND = (auto(), "evals", "The requested evaluation question set does not exist.")
    EVALUATION_QUESTION_VERSION_CONFLICT = (
        auto(),
        "evals",
        "The evaluation question is not at its expected saved version.",
    )
    EVALUATION_REJUDGE_CONFLICT = (auto(), "evals", "The evaluation answers cannot be rejudged in their current state.")
    EVALUATION_REQUEST_KEY_INVALID = (
        auto(),
        "evals",
        "The evaluation request key must not contain surrounding whitespace.",
    )
    EVALUATION_REQUEST_KEY_RETIRED = (
        auto(),
        "evals",
        "The accepted evaluation was removed and its request key cannot be reused.",
    )
    EVALUATION_RERUN_CONFLICT = (auto(), "evals", "The evaluation answers cannot be rerun in their current state.")
    EVALUATION_RUN_NOT_FOUND = (auto(), "evals", "The requested evaluation run does not exist.")
    EVALUATION_RUN_REQUEST_INVALID = (auto(), "evals", "The evaluation run request violates its launch constraints.")
    EVALUATION_SAVED_CONFIG_MISMATCH = (
        auto(),
        "evals",
        "The selected answers do not match the saved agent configuration.",
    )
    EVALUATION_SAVED_CONFIG_MISSING = (auto(), "evals", "The evaluation run has no retained agent configuration.")
    EVALUATION_SEEDED_GOAL_REQUIRED = (auto(), "evals", "The conversation has no seeded goal turn to collect.")
    EVALUATION_SKILL_PREVIEW_DRAFT_REQUIRED = (
        auto(),
        "evals",
        "Skill previews must be started or recovered from their draft Save panel.",
    )
    EVALUATION_SKILL_SAVE_REQUIRED = (
        auto(),
        "evals",
        "The skill draft must be saved before adopting an agent configuration.",
    )
    EVALUATION_SOURCE_CHANGED = (auto(), "evals", "The evaluation question's source changed since it was read.")
    EVALUATION_WORKFLOW_CONTINUATION_REQUIRED = (
        auto(),
        "evals",
        "The evaluation turn requires a workflow-backed continuation.",
    )
    EVAL_ENVIRONMENT_UNAVAILABLE = (auto(), "evals", "The evaluation environment is unavailable.")

    PERSONAL_SCOPE_REQUIRED = "personal_scope_required", "scopes", "The operation needs a personal scope."
    PLATFORM_CREDENTIAL_UNAVAILABLE = auto(), "core", "Platform credentials are temporarily unavailable."
    PROMPT_BLOCK_ALREADY_EXISTS = auto(), "prompts", "Example message: Prompt block '...' already exists."
    PROMPT_BLOCK_INVALID = "prompt_block_invalid", "prompts", "The prompt block definition is invalid."
    PROMPT_BLOCK_NOT_EDITABLE = (
        "prompt_block_not_editable",
        "prompts",
        "The prompt block is built in or owned elsewhere and cannot be edited.",
    )
    PROMPT_BLOCK_NOT_FOUND = "prompt_block_not_found", "prompts", "Example message: Prompt block '...' not found."
    PROMPT_BLOCK_REFERENCED = (
        "prompt_block_referenced",
        "prompts",
        "Example message: Prompt block is selected by active agent configurations.",
    )
    PROMPT_BLOCK_REVISION_CONFLICT = auto(), "prompts", "Example message: The prompt block changed since it was read."
    PROMPT_BLOCK_SCOPE_INVALID = auto(), "prompts", "Example message: Prompt-block ownership scope is unavailable."
    PROMPT_BLOCK_SCOPE_UNAVAILABLE = (
        "prompt_block_scope_unavailable",
        "prompts",
        "Example message: Prompt-block ownership validation is temporarily unavailable.",
    )
    PROMPT_BLOCK_SNAPSHOT_MALFORMED = auto(), "prompts", "Example message: Previous prompt block snapshot is malformed."
    PROMPT_BLOCK_SNAPSHOT_MISSING = auto(), "prompts", "Example message: Prompt block '...' has no previous snapshot."
    PROMPT_BLOCK_VERSION_INCOMPATIBLE = (
        "prompt_block_version_incompatible",
        "prompts",
        "Example message: The historical prompt identity is incompatible.",
    )
    PROMPT_BLOCK_VERSION_INVALID = auto(), "prompts", "Example message: The retained prompt definition is invalid."
    PROMPT_BLOCK_VERSION_NOT_FOUND = auto(), "prompts", "Example message: No stored prompt definition for revision ...."
    PROMPT_BUILDER_VIRTUAL_CUSTOM_INSTRUCTIONS_UNSUPPORTED = (
        "prompt_builder_virtual_custom_instructions_unsupported",
        "prompts",
        "Example message: This block-authority configuration contains unsupported virtual custom instructions.",
    )
    PROMPT_CATALOG_REVISION_CONFLICT = (
        "prompt_catalog_revision_conflict",
        "prompts",
        "Example message: The prompt block catalog changed since it was read.",
    )
    PROMPT_COMPOSITION_INVALID = "prompt_composition_invalid", "prompts", "The prompt composition is invalid."
    PROMPT_CONFIG_REVISION_CONFLICT = (
        "prompt_config_revision_conflict",
        "prompts",
        "Example message: The agent's prompt composition changed since it was read.",
    )
    PROMPT_CONFIG_UNAVAILABLE = auto(), "prompts", "Prompt configuration is temporarily unavailable."
    PROMPT_CONFIGURATION_INVALID = (
        "prompt_configuration_invalid",
        "prompts",
        (
            "Example message: The saved prompt configuration references unavailable blocks. Open Prompt "
            "Builder to repair it."
        ),
    )
    PROMPT_PREVIEW_FAILED = "prompt_preview_failed", "prompts", "Example message: Failed to preview the prompt."
    PROMPT_PREVIEW_INVALID = "prompt_preview_invalid", "prompts", "The prompt preview request is invalid."
    PROVIDER_TOKEN_COUNT_RATE_LIMITED = (
        "provider_token_count_rate_limited",
        "prompts",
        "Example message: Token counting request limit reached. Try again later.",
    )
    PROVIDER_TOKEN_COUNT_UNAVAILABLE = (
        "provider_token_count_unavailable",
        "prompts",
        "Example message: Provider token counting is unavailable. Try again.",
    )
    QUESTION_SET_CREATE_DELETED = (
        "question_set_create_deleted",
        "evals",
        "The question set created with this Idempotency-Key was deleted since.",
    )
    QUESTION_SET_IDEMPOTENCY_CONFLICT = (
        "question_set_idempotency_conflict",
        "evals",
        "The Idempotency-Key was already used for a different question set; details.question_set_id names it.",
    )
    RATE_LIMITED = "rate_limited", "core", "Too many requests; retry after the indicated delay."
    READ_ONLY_CONVERSATION = "read_only_conversation", "conversations", "The conversation is read-only for the caller."
    REASONING_NOT_SUPPORTED = auto(), "llm", "The selected model cannot honour the requested reasoning control."
    REFRESH_BUDGET_UNAVAILABLE = (
        "refresh_budget_unavailable",
        "knowledge_bases",
        "Example message: Budget context is unavailable for knowledge-base refresh.",
    )
    REFRESH_CONFLICT = auto(), "knowledge_bases", "A knowledge base refresh conflicts with work already running."
    REFRESH_INVALID_STATE = auto(), "knowledge_bases", "Example message: refresh job has an invalid refresh."
    REFRESH_JOB_MISSING = (
        "refresh_job_missing",
        "knowledge_bases",
        "Example message: refresh job was submitted but could not be read back.",
    )
    REFRESH_NOT_FOUND = "refresh_not_found", "knowledge_bases", "Example message: refresh job not found."
    REFRESH_NOT_SUPPORTED = "refresh_not_supported", "knowledge_bases", "The knowledge base source cannot be refreshed."
    REFRESH_RESULT_INVALID = auto(), "knowledge_bases", "Example message: Completed refresh job has an invalid result."
    REFRESH_RESULT_MISSING = auto(), "knowledge_bases", "Example message: Completed refresh job has no durable result."
    REFRESH_RESULT_UNAVAILABLE = auto(), "knowledge_bases", "Example message: Completed refresh result is unavailable."
    REINDEX_BUDGET_UNAVAILABLE = (
        "reindex_budget_unavailable",
        "knowledge_bases",
        "Example message: Budget context is unavailable for knowledge-base reindex.",
    )
    REINDEX_CONFLICT = auto(), "knowledge_bases", "A knowledge base reindex conflicts with work already running."
    REINDEX_INVALID_STATE = auto(), "knowledge_bases", "Example message: reindex job has an invalid reindex."
    REINDEX_JOB_MISSING = (
        "reindex_job_missing",
        "knowledge_bases",
        "Example message: reindex job was submitted but could not be read back.",
    )
    REINDEX_NOT_FOUND = "reindex_not_found", "knowledge_bases", "Example message: reindex job not found."
    REINDEX_NOT_SUPPORTED = "reindex_not_supported", "knowledge_bases", "The knowledge base cannot be reindexed."
    REINDEX_RESULT_INVALID = auto(), "knowledge_bases", "Example message: Completed reindex job has an invalid result."
    REINDEX_RESULT_MISSING = auto(), "knowledge_bases", "Example message: Completed reindex job has no durable result."
    REINDEX_RESULT_UNAVAILABLE = auto(), "knowledge_bases", "Example message: Completed reindex result is unavailable."
    REQUEST_COORDINATION_UNAVAILABLE = auto(), "core", "Request ownership could not be confirmed; retry shortly."
    REQUEST_INVALID = "request_invalid", "core", "Request validation failed; details.errors lists each field error."
    REQUEST_RATE_LIMIT_EXCEEDED = "request_rate_limit_exceeded", "core", "The route's request rate limit was reached."
    REQUEST_RATE_LIMIT_UNAVAILABLE = (
        "request_rate_limit_unavailable",
        "core",
        "The route rate limiter is unavailable, so the request was refused.",
    )
    REQUEST_TOO_LARGE = "request_too_large", "core", "The request body exceeds the configured size limit."
    REQUIRED_TOOL_CONFLICT = "required_tool_conflict", "catalog", "A tool that requires this resource still uses it."
    ROOT_TURN_BUSY = "root_turn_busy", "conversations", "The conversation's root turn is busy; retry when it finishes."
    RUN_BUDGET_REACHED = "run_budget_reached", "budget", "The run's spend cap was reached before the request was sent."
    KNOWLEDGE_BASE_ID_INVALID = (auto(), "scopes", "The knowledge-base identifier must be a UUID.")
    SCOPE_BUDGET_AUTHORITY_UNAVAILABLE = (
        auto(),
        "scopes",
        "The budget authority is unavailable; the scoped change was not saved.",
    )
    SCOPE_BUDGET_OVERRIDE_INVALID = (auto(), "scopes", "The scoped budget override request is invalid.")
    SCOPE_CONFIG_CONFLICT = (auto(), "scopes", "The scoped configuration changed since it was read.")
    SCOPE_DIRECTORY_UNAVAILABLE = (auto(), "scopes", "The scope directory is temporarily unavailable.")
    SCOPE_EFFECTIVE_CONFIG_INVALID = (auto(), "scopes", "The effective scope configuration request is invalid.")
    SCOPE_HIERARCHY_UNAVAILABLE = (auto(), "scopes", "The scope hierarchy is temporarily unavailable.")
    SCOPE_OVERRIDE_INVALID = (auto(), "scopes", "The scoped override request is invalid.")
    SCOPE_PARENT_INVALID = (auto(), "scopes", "Parent scope fields must be nonempty and supplied together.")
    SCOPE_OPERATION_UNSUPPORTED = (auto(), "scopes", "This operation is unavailable at this scope level.")
    SCOPE_MANAGEMENT_DENIED = (auto(), "scopes", "Scope management was refused.")
    SCOPE_MANAGEMENT_CONFLICT = (auto(), "scopes", "A scope already exists or its revision has changed.")
    SCOPE_WRITE_NOT_STARTED = (auto(), "scopes", "The scope write was not started because audit is unavailable.")
    SCOPE_WRITE_UNCONFIRMED = (auto(), "scopes", "The scope write could not be confirmed. Check before retrying.")
    SCOPE_PATH_INVALID = (auto(), "scopes", "The requested scope path does not match the canonical resolved hierarchy.")
    SCOPE_PROVIDER_ID_INVALID = (auto(), "scopes", "The scope provider identifier must be nonempty.")
    SCOPE_PROVIDER_NOT_FOUND = (auto(), "scopes", "The requested scope provider is not configured.")
    SCOPE_PROVIDER_UNAVAILABLE = (auto(), "scopes", "The configured scope provider cannot be loaded.")
    SCOPE_REFERENCE_INCOMPLETE = (auto(), "scopes", "The scope type and identifier must be supplied together.")
    SCOPE_REFERENCE_INVALID = (auto(), "scopes", "Scope reference values must be nonempty and unpadded.")
    SCOPE_REFERENCE_VALIDATION_UNAVAILABLE = (
        auto(),
        "scopes",
        "The scope reference validator is temporarily unavailable.",
    )
    SCOPE_RESOURCE_BINDING_INVALID = (auto(), "scopes", "The scoped resource binding request is invalid.")
    SCOPE_RESOURCE_TYPE_REQUIRED = (auto(), "scopes", "A resource identifier requires a resource type.")
    SCOPE_SESSION_HIERARCHY_FORBIDDEN = (
        auto(),
        "scopes",
        "The runtime session may only enumerate its own scope hierarchy.",
    )
    SCOPE_SESSION_PARENT_REQUIRED = (auto(), "scopes", "The runtime session must name its parent scope.")
    SCOPE_TENANT_MAPPING_INVALID = (auto(), "scopes", "The scoped tenant mapping request is invalid.")
    SCOPE_TENANT_MAPPING_NOT_FOUND = (auto(), "scopes", "The tenant mapping could not be resolved.")

    SCOPE_DIRECTORY_LOADING = auto(), "core", "Scope directory options are still loading; retry shortly."
    SERVER_ERROR = "server_error", "core", "An unexpected server failure; the request id correlates the server logs."
    SERVICE_UNAVAILABLE = auto(), "core", "A dependency is temporarily unavailable; retrying may succeed."
    SKILL_ASSIGNMENT_CONFLICT = auto(), "skills", "The skill assignment conflicts with an existing assignment."
    SKILL_DEFINITION_INVALID = "skill_definition_invalid", "skills", "The skill definition is invalid."
    SKILL_DRAFT_INVALID = "skill_draft_invalid", "skills", "Example message: The persisted skill draft is invalid."
    SKILL_FILE_NOT_FOUND = "skill_file_not_found", "skills", "Example message: File '...' not found for skill '...'."
    SKILL_IMPORT_INVALID = "skill_import_invalid", "skills", "The skill import is invalid."
    SKILL_NAME_TAKEN = (
        "skill_name_taken",
        "skills",
        "Example message: Skill '...' is managed via /brand-profile. Edit the structured profile instead.",
    )
    SKILL_NOT_EDITABLE = (
        "skill_not_editable",
        "skills",
        "Example message: Skill '...' is managed via /brand-profile. Edit the structured profile instead.",
    )
    SKILL_NOT_FOUND = "skill_not_found", "skills", "Example message: Skill '...' not found."
    SKILL_PREVIEW_CONFLICT = auto(), "skills", "Example message: Reload the draft and its preview before continuing."
    SKILL_PREVIEW_NOT_FOUND = "skill_preview_not_found", "skills", "Example message: Skill preview was not found."
    SKILL_REVISION_CONFLICT = (
        "skill_revision_conflict",
        "skills",
        "Example message: The skill changed since it was read; reload it and retry.",
    )
    SKILL_UNAVAILABLE = (
        "skill_unavailable",
        "skills",
        "Example message: Skill '...' is unavailable and cannot be assigned to an agent.",
    )
    SKILL_VERSION_NOT_FOUND = auto(), "skills", "Example message: No stored definition for skill revision ...."
    SLIDE_PREVIEW_NOT_READY = (
        "slide_preview_not_ready",
        "documents",
        "Example message: The slide preview is not ready yet. Try again shortly or download the original.",
    )
    SLIDE_PREVIEW_STORAGE_UNAVAILABLE = (
        "slide_preview_storage_unavailable",
        "documents",
        "Example message: File storage is unavailable. Try again shortly or contact an administrator.",
    )
    SLIDE_PREVIEW_UNAVAILABLE = (
        "slide_preview_unavailable",
        "documents",
        "Example message: Re-upload or rebuild this deck to prepare a preview.",
    )
    SLIDE_PREVIEW_UNSUPPORTED = (
        "slide_preview_unsupported",
        "documents",
        "Example message: Slide previews require a PowerPoint (.pptx) original.",
    )
    SOURCE_INVENTORY_UNTRACKED = (
        "source_inventory_untracked",
        "knowledge_bases",
        (
            "Example message: This knowledge base has files added before file tracking. Its content stays"
            " searchable; recreate the knowledge base to change its files."
        ),
    )
    SOURCE_QUESTIONS_NOT_IN_RUN = auto(), "evals", "A rerun selects question ids that are not in its source run."
    SOURCE_REMOVAL_CONFLICT = (
        "source_removal_conflict",
        "knowledge_bases",
        "The knowledge base source cannot be removed in its current state.",
    )
    SOURCE_RETRY_BUDGET_UNAVAILABLE = (
        "source_retry_budget_unavailable",
        "knowledge_bases",
        "Example message: Budget context is unavailable for retry.",
    )
    SOURCE_CHANGE_REQUEST_REUSED = (auto(), "agent_lab", "The request id was already used for a different selection.")
    SOURCE_RETRY_CONFLICT = (
        "source_retry_conflict",
        "knowledge_bases",
        "The knowledge base source cannot be retried in its current state.",
    )
    SOURCE_UPLOAD_BUDGET_UNAVAILABLE = (
        "source_upload_budget_unavailable",
        "knowledge_bases",
        "Example message: Budget context is unavailable for document ingestion.",
    )
    SOURCE_UPLOAD_CONFLICT = (
        "source_upload_conflict",
        "knowledge_bases",
        "The knowledge base source upload conflicts with its current state.",
    )
    TENANT_BOOTSTRAP_DEFERRED = auto(), "core", "Tenant catalog convergence is already in progress; retry shortly."
    TENANT_CONTEXT_MISMATCH = auto(), "knowledge_bases", "Example message: Tenant context differs from principal."
    TENANT_MODEL_POLICY_VIOLATION = auto(), "llm", "The tenant's model policy blocks this model request."
    TENANT_SCHEMA_NOT_READY = "tenant_schema_not_ready", "core", "The tenant database is being upgraded; retry shortly."
    TENANT_STORAGE_NOT_PROVISIONED = auto(), "core", "Tenant storage is not provisioned; an operator must configure it."
    TENANT_STORAGE_UNAVAILABLE = "tenant_storage_unavailable", "core", "Tenant storage is unavailable or misconfigured."
    TOOL_ASSIGNED = (
        "tool_assigned",
        "tools",
        "Example message: Tool '...' is assigned to ... agent(s); unassign it from every agent before deleting.",
    )
    TOOL_ASSIGNMENT_CONFLICT = auto(), "tools", "The tool assignment conflicts with an existing assignment."
    TOOL_DRAFT_PREVIEW_ARGUMENTS_INVALID = (
        "tool_draft_preview_arguments_invalid",
        "tools",
        "Example message: Sample arguments do not match the declared parameters.",
    )
    TOOL_DRAFT_PREVIEW_CONFLICT = auto(), "tools", "The tool draft changed since the preview started."
    TOOL_APPROVAL_WAIVER_FORBIDDEN = "tool_approval_waiver_forbidden", "tools", "Only an admin waives approval."
    TOOL_IN_USE_BY_OTHER_AGENTS = "tool_in_use_by_other_agents", "tools", "Unassign it before unsharing."
    TOOL_PRIVATE_TO_CREATOR = "tool_private_to_creator", "tools", "Share the tool before assigning it elsewhere."
    TOOL_INTEGRATIONS_FORBIDDEN = "tool_integrations_forbidden", "tools", "Only an admin sets a tool's integrations."
    TOOL_CHANGE_FORBIDDEN = "tool_change_forbidden", "tools", "Only the tool's creator or a tenant admin may change it."
    TOOL_DRAFT_PREVIEW_FORBIDDEN = auto(), "tools", "The caller may not preview this tool draft."
    TOOL_DRAFT_PREVIEW_INVALID = (
        "tool_draft_preview_invalid",
        "tools",
        "Example message: Check the saved draft definition before previewing it.",
    )
    TOOL_INVALID = "tool_invalid", "tools", "The tool definition is invalid."
    TOOL_NAME_TAKEN = "tool_name_taken", "tools", "Example message: Tool name '...' is reserved."
    TOOL_NOT_DELETABLE = (
        "tool_not_deletable",
        "tools",
        "Example message: Tool '...' is a ... tool and is removed by its owner, not deleted here.",
    )
    TOOL_NOT_EDITABLE = (
        "tool_not_editable",
        "tools",
        "Example message: Tool '...' is a ... tool; only its availability and approval can change.",
    )
    TOOL_NOT_FOUND = "tool_not_found", "tools", "Example message: Tool '...' not found."
    TOOL_NOT_PORTABLE = "tool_not_portable", "tools", "Example message: Only authored custom tools can be exported."
    TOOL_PERMISSION_REVIEW_REQUIRED = (
        "tool_permission_review_required",
        "tools",
        "Example message: The draft changed. Review its permissions again.",
    )
    TOOL_PERMISSION_REVIEW_STALE = (
        "tool_permission_review_stale",
        "tools",
        "Example message: The tool changed after review. Review its permissions again.",
    )
    TOOL_REGISTRATION_CONFLICT = (
        "tool_registration_conflict",
        "tools",
        "Example message: The tool registration changed; reload the catalog and retry.",
    )
    TOOL_REGISTRY_INVALIDATION_FAILED = (
        "tool_registry_invalidation_failed",
        "mcp",
        "Example message: The MCP change was saved but the tool registry could not be refreshed.",
    )
    TOOL_REQUIRED = "tool_required", "tools", "A tool is required for this operation."
    TOOL_REVISION_CONFLICT = (
        "tool_revision_conflict",
        "tools",
        "Example message: The tool changed since it was read; reload it and retry.",
    )
    TOOL_SANDBOX_UNAVAILABLE = "tool_sandbox_unavailable", "tools", "The tool sandbox is unavailable."
    TOOL_UNAVAILABLE = auto(), "tools", "Example message: Tool '...' is unavailable and cannot be assigned to an agent."
    TOOL_UNLOADABLE = "tool_unloadable", "tools", "Example message: Tool '...' cannot be loaded: ..."
    TOOL_VERSION_INVALID = "tool_version_invalid", "tools", "Example message: The retained tool definition is invalid."
    TOOL_VERSION_NOT_FOUND = auto(), "tools", "Example message: No stored definition for tool revision ...."
    TOOL_VERSION_RUNTIME_UNSUPPORTED = (
        "tool_version_runtime_unsupported",
        "tools",
        "Example message: Migrate this historical runtime explicitly before restoring it.",
    )
    TURN_IN_FLIGHT = "turn_in_flight", "conversations", "Another turn is running in this conversation."
    TURN_RECOVERY_REQUIRED = auto(), "conversations", "The failed turn must be recovered before it can be retried."
    TURN_REGENERATION_REFUSED = auto(), "turn_operations", "Example message: This accepted turn cannot be regenerated."
    UNSUPPORTED_MEDIA_TYPE = (
        "http_415",
        "core",
        "The request's file or content type is not accepted. Transitional: the value is the code HTTP 415 always sent.",
    )
    USER_BUDGET_LIMIT_REACHED = "user_budget_limit_reached", "core", "The caller's monthly LLM budget is reached."
    VALIDATION_ERROR = "validation_error", "core", "A request value is outside what the server accepts."
    WIKI_CITATION_UNAVAILABLE = auto(), "wiki", "Example message: The cited wiki revision is unavailable."
    WIKI_DESTINATION_EXISTS = auto(), "wiki", "Example message: A wiki page already exists at the destination path."
    WIKI_PAGE_CONFLICT = "wiki_page_conflict", "wiki", "Example message: Wiki page changed since it was loaded."
    WIKI_PAGE_EXISTS = "wiki_page_exists", "wiki", "A wiki page already exists at that path."
    WIKI_PAGE_NOT_FOUND = "wiki_page_not_found", "wiki", "Example message: Wiki page no longer exists."
    WIKI_TEAM_CHANGE_FORBIDDEN = auto(), "wiki", "Only people change or delete team wiki pages over the API."
    WIKI_PAGE_VERSION_NOT_FOUND = (
        "wiki_page_version_not_found",
        "wiki",
        "Example message: Wiki page version not found; it may have been restored or expired.",
    )
    CATALOG_OWNERSHIP_UNAVAILABLE = (
        "CATALOG_OWNERSHIP_UNAVAILABLE",
        "catalog",
        "Catalog ownership could not be resolved; retry shortly.",
    )

    AGENT_LAB_CANDIDATE_CONVERSATION_NOT_FOUND = (
        "agent_lab_candidate_conversation_not_found",
        "conversations",
        "The conversation is not an Agent Lab candidate conversation.",
    )
    ARTIFACT_PRIVATE_SNAPSHOT_WITHHELD = (
        "artifact_private_snapshot_withheld",
        "conversations",
        "The request snapshot contains private artifact authoring payloads.",
    )
    CONVERSATION_CACHED_RESULT_ITEMS_NOT_FOUND = (
        "conversation_cached_result_items_not_found",
        "conversations",
        "The cached tool result has no accessible item list.",
    )
    CONVERSATION_CACHED_RESULT_NOT_FOUND = (
        "conversation_cached_result_not_found",
        "conversations",
        "The cached tool result does not exist or is not visible in this conversation.",
    )
    CONVERSATION_COMPARE_RESPONSE_UNAVAILABLE = (
        "conversation_compare_response_unavailable",
        "conversations",
        "The selected comparison response is no longer available.",
    )
    CONVERSATION_COMPARE_VARIANT_NOT_FOUND = (
        "conversation_compare_variant_not_found",
        "conversations",
        "The requested comparison variant does not exist in this conversation.",
    )
    CONVERSATION_CONTEXT_FILTER_INCOMPLETE = (
        "conversation_context_filter_incomplete",
        "conversations",
        "Conversation context filters must include the system, type and identifier together.",
    )
    CONVERSATION_CONTEXT_USAGE_NOT_FOUND = (
        "conversation_context_usage_not_found",
        "conversations",
        "Context usage was not captured for the requested call.",
    )
    CONVERSATION_CREATE_INVALID = (
        "conversation_create_invalid",
        "conversations",
        "The conversation creation request violates a conversation constraint.",
    )
    CONVERSATION_DATASET_NOT_FOUND = (
        "conversation_dataset_not_found",
        "conversations",
        "The requested dataset does not exist in this conversation.",
    )
    CONVERSATION_DATASET_UNAVAILABLE = (
        "conversation_dataset_unavailable",
        "conversations",
        "The cached tool output cannot be used as a dataset with its declared schema.",
    )
    CONVERSATION_DATE_RANGE_INVALID = auto(), "conversations", "The conversation date range must end after it starts."
    CONVERSATION_DEBUG_ACCESS_REQUIRED = (
        "conversation_debug_access_required",
        "conversations",
        "Reading conversation debug output requires debug access.",
    )
    CONVERSATION_FEEDBACK_TARGET_INVALID = auto(), "conversations", "Feedback requires a visible assistant message."
    CONVERSATION_FILTER_INVALID = auto(), "conversations", "The conversation query contains invalid filter values."
    CONVERSATION_GRANT_INVALID = (
        "conversation_grant_invalid",
        "conversations",
        "The conversation grant has an invalid grantee or access level.",
    )
    CONVERSATION_GRANT_NOT_FOUND = auto(), "conversations", "The requested conversation grant does not exist."
    CONVERSATION_MARKER_FILTER_INVALID = (
        "conversation_marker_filter_invalid",
        "conversations",
        "The conversation marker query contains invalid filter values.",
    )
    CONVERSATION_MARKER_NOT_FOUND = auto(), "conversations", "The requested conversation marker does not exist."
    CONVERSATION_MESSAGE_CREATE_FAILED = auto(), "conversations", "The conversation message could not be persisted."
    CONVERSATION_MESSAGE_REPLACED = auto(), "conversations", "The conversation message was concurrently replaced."
    CONVERSATION_OFFSET_UNSUPPORTED = (
        "conversation_offset_unsupported",
        "conversations",
        "Conversation listing requires cursor pagination instead of offset.",
    )
    CONVERSATION_ORIGIN_INVALID = auto(), "conversations", "The requested conversation origin is unsupported."
    CONVERSATION_OWNER_FILTER_CONFLICT = (
        "conversation_owner_filter_conflict",
        "conversations",
        "A conversation query cannot specify both owner filter forms.",
    )
    CONVERSATION_OWNER_FILTER_INVALID = (
        "conversation_owner_filter_invalid",
        "conversations",
        "The conversation owner filter must use canonical principal identifiers.",
    )
    CONVERSATION_OWNER_GRANT_REQUIRED = (
        "conversation_owner_grant_required",
        "conversations",
        "The owner grant cannot be revoked through direct sharing.",
    )
    CONVERSATION_PART_NOT_FOUND = auto(), "conversations", "The requested conversation message part does not exist."
    CONVERSATION_REQUEST_SNAPSHOT_NOT_FOUND = (
        "conversation_request_snapshot_not_found",
        "conversations",
        "The provider request snapshot does not exist in this conversation.",
    )
    CONVERSATION_RUN_CURSOR_INVALID = (
        "conversation_run_cursor_invalid",
        "conversations",
        "The conversation run event cursor is invalid or disagrees with another cursor.",
    )
    CONVERSATION_RUN_EVENTS_EXPIRED = (
        "conversation_run_events_expired",
        "conversations",
        "The run event history has expired; read the conversation snapshot.",
    )
    CONVERSATION_RUN_EVENTS_UNAVAILABLE = auto(), "conversations", "The conversation run event store is unavailable."
    CONVERSATION_RUN_FILTER_INVALID = (
        "conversation_run_filter_invalid",
        "conversations",
        "The conversation run query contains invalid filter values.",
    )
    CONVERSATION_RUN_NOT_FOUND = auto(), "conversations", "The requested run does not exist in this conversation."
    CONVERSATION_SEARCH_QUERY_EMPTY = auto(), "conversations", "The conversation search query must not be blank."
    CONVERSATION_STREAM_CURSOR_INVALID = (
        "conversation_stream_cursor_invalid",
        "conversations",
        "The conversation stream cursor is invalid or its sequence does not match.",
    )
    CONVERSATION_TENANT_ACCESS_REQUIRED = (
        "conversation_tenant_access_required",
        "conversations",
        "Listing conversations across users requires tenant-wide conversation access.",
    )
    CONVERSATION_TENANT_MISMATCH = (
        "conversation_tenant_mismatch",
        "conversations",
        "The conversation scope does not belong to the authenticated tenant.",
    )
    CONVERSATION_TIMELINE_OWNERSHIP_CHANGED = (
        "conversation_timeline_ownership_changed",
        "conversations",
        "Conversation timeline ownership changed; reload before retrying.",
    )
    CONVERSATION_TIMELINE_UNAVAILABLE = (
        "conversation_timeline_unavailable",
        "conversations",
        "Conversation timeline ownership cannot be established.",
    )
    CONVERSATION_TOPIC_SCOPE_REQUIRED = auto(), "conversations", "Conversation topic filters require tenant scope."
    CONVERSATION_TRUNCATION_BLOCKED = (
        "conversation_truncation_blocked",
        "conversations",
        "The conversation cannot be truncated in its current state.",
    )
    CONVERSATION_UNREAD_COUNT_UNSUPPORTED = (
        "conversation_unread_count_unsupported",
        "conversations",
        "Aggregate conversation counts do not support unread filtering.",
    )
    GOAL_AGENT_REQUIRED = ("goal_agent_required", "conversations", "Starting a goal requires a conversation agent.")
    GOAL_ALREADY_ACTIVE = ("goal_already_active", "conversations", "The conversation already has an active goal.")
    GOAL_BLOCKED = ("goal_blocked", "conversations", "The goal needs a chat reply before it can be checked.")
    GOAL_BUDGET_CONTEXT_UNAVAILABLE = (
        "goal_budget_context_unavailable",
        "conversations",
        "The trusted budget context needed to run a goal is unavailable.",
    )
    GOAL_CHECK_ALREADY_QUEUED = auto(), "conversations", "An immediate check of the goal is already queued."
    GOAL_FEATURE_DISABLED = ("goal_feature_disabled", "conversations", "Goals are disabled for the current tenant.")
    GOAL_NOT_FOUND = ("goal_not_found", "conversations", "The requested conversation goal does not exist.")
    GOAL_OPEN_NOT_FOUND = ("goal_open_not_found", "conversations", "The conversation has no open goal to check.")
    GOAL_PAUSED = ("goal_paused", "conversations", "The goal must be resumed before it can be checked.")
    GOAL_REQUEST_INVALID = auto(), "conversations", "The requested goal change violates a goal constraint."
    GOAL_RUN_IN_FLIGHT = ("goal_run_in_flight", "conversations", "An agent is already working on the goal.")
    GOAL_STATE_CONFLICT = auto(), "conversations", "The requested action conflicts with the current goal state."
    GOAL_VERSION_CONFLICT = ("goal_version_conflict", "conversations", "The goal changed since it was read.")

    AGENT_LAB_ACCEPTED_EVALUATION_UNAVAILABLE = (
        auto(),
        "agent_lab",
        "The accepted evaluation could not be loaded; refresh to recover it.",
    )
    AGENT_LAB_BASELINE_JUDGE_REQUEST_UNAVAILABLE = (auto(), "agent_lab", "The original judge request is unavailable.")
    AGENT_LAB_BASELINE_LAYOUT_INVALID = (auto(), "agent_lab", "The retained repeated-question layout is inconsistent.")
    AGENT_LAB_BASELINE_MODEL_MISMATCH = (
        auto(),
        "agent_lab",
        "The retained provider model differs from the evaluation baseline.",
    )
    AGENT_LAB_BASELINE_QUESTIONS_INVALID = (
        auto(),
        "agent_lab",
        "The retained questions do not satisfy the current evaluation contract.",
    )
    AGENT_LAB_BASELINE_QUESTION_UNAVAILABLE = (auto(), "agent_lab", "The original evaluation question is unavailable.")
    AGENT_LAB_BASELINE_SETTINGS_INVALID = (
        auto(),
        "agent_lab",
        "The retained baseline parameters do not satisfy the current contract.",
    )
    AGENT_LAB_BASELINE_SNAPSHOT_INCOMPLETE = (
        auto(),
        "agent_lab",
        "The original request snapshot lacks the settings needed to reproduce the baseline.",
    )
    AGENT_LAB_BUDGET_CONTEXT_REQUIRED = (
        auto(),
        "agent_lab",
        "The Lab operation requires the caller's trusted budget context.",
    )
    AGENT_LAB_CANDIDATES_LOCKED = (auto(), "agent_lab", "Candidates cannot change after comparison prompts are sent.")
    AGENT_LAB_CANDIDATE_CONFLICT = auto(), "agent_lab", "The candidate changed while the Lab operation was in progress."
    AGENT_LAB_CANDIDATE_IDENTITIES_DUPLICATED = (
        auto(),
        "agent_lab",
        "The Lab comparison has duplicate candidate identities.",
    )
    AGENT_LAB_CANDIDATE_LIMIT_EXCEEDED = (auto(), "agent_lab", "The Lab session exceeds the supported candidate limit.")
    AGENT_LAB_CANDIDATE_NOT_FOUND = (auto(), "agent_lab", "The requested Lab candidate does not exist in this session.")
    AGENT_LAB_CANDIDATE_REFERENCE_INVALID = (
        auto(),
        "agent_lab",
        "The saved response references an unknown Lab candidate.",
    )
    AGENT_LAB_CANDIDATE_REQUIRED = auto(), "agent_lab", "The Lab operation requires at least one configured candidate."
    AGENT_LAB_CANDIDATE_UNAVAILABLE = (auto(), "agent_lab", "The selected Lab candidate cannot run.")
    AGENT_LAB_COMPARISON_ADMISSION_UNAVAILABLE = (
        auto(),
        "agent_lab",
        "Comparison admission is unavailable; no model request was started.",
    )
    AGENT_LAB_COMPARISON_ANSWERS_INVALID = (
        auto(),
        "agent_lab",
        "A comparison requires two to six completed nonempty answers.",
    )
    AGENT_LAB_COMPARISON_INVALID = (auto(), "agent_lab", "The advisory comparison request is invalid.")
    AGENT_LAB_COMPARISON_TOO_LARGE = (
        auto(),
        "agent_lab",
        "The selected answers exceed the advisory comparison size limit.",
    )
    AGENT_LAB_DISPATCH_CONFLICT = (
        auto(),
        "agent_lab",
        "The accepted Lab dispatch no longer matches the current candidate state.",
    )
    AGENT_LAB_DRAFT_CONFIG_CONFLICT = (
        auto(),
        "agent_lab",
        "A draft's selections or resource changes contradict its resource changes or the setup it builds on.",
    )
    AGENT_LAB_EVALUATION_AGENT_MISMATCH = (auto(), "agent_lab", "Evaluation improvements must use the original agent.")
    AGENT_LAB_EVALUATION_ORIGIN_REQUIRED = (auto(), "agent_lab", "The Lab session must originate from an evaluation.")
    AGENT_LAB_EVALUATION_REQUEST_INVALID = (auto(), "agent_lab", "The Lab evaluation request is invalid.")
    AGENT_LAB_EVALUATION_REQUIRED = (auto(), "agent_lab", "The Lab session has no evaluation configuration to select.")
    AGENT_LAB_EVIDENCE_TOO_LARGE = (auto(), "agent_lab", "The source evidence exceeds the recommendation size limit.")
    AGENT_LAB_FORK_NAME_REQUIRED = (auto(), "agent_lab", "Fork promotion requires an agent name.")
    AGENT_LAB_HELD_OUT_VALIDATION_REQUIRED = (
        auto(),
        "agent_lab",
        "Promotion requires questions held out from the original evaluation.",
    )
    AGENT_LAB_INITIAL_CONFIG_UNAVAILABLE = (
        auto(),
        "agent_lab",
        "The promoted agent has no retained initial configuration.",
    )
    AGENT_LAB_MESSAGE_INVALID = (auto(), "agent_lab", "The Lab message request is invalid.")
    AGENT_LAB_MESSAGE_NOT_FOUND = (auto(), "agent_lab", "The requested Lab message does not exist.")
    AGENT_LAB_MODEL_SETTINGS_REQUIRED = (
        auto(),
        "agent_lab",
        "The proposed model and reasoning settings must be selected explicitly.",
    )
    AGENT_LAB_NO_MEASURED_IMPROVEMENT = (
        auto(),
        "agent_lab",
        "The candidate has no measured improvement over its paired baseline.",
    )
    AGENT_LAB_ORIGINAL_RESPONSE_READONLY = (
        auto(),
        "agent_lab",
        "The preserved original response cannot be changed or promoted.",
    )
    AGENT_LAB_PAIRED_BASELINE_MISMATCH = (
        auto(),
        "agent_lab",
        "The paired baseline does not match the preserved source configuration.",
    )
    AGENT_LAB_PAIRED_BASELINE_REQUIRED = auto(), "agent_lab", "Promotion requires validation against a paired baseline."
    AGENT_LAB_PROMOTED_CONFIG_INVALID = (auto(), "agent_lab", "The saved promoted agent configuration is invalid.")
    AGENT_LAB_PROMOTION_CONFIG_CONFLICT = (
        auto(),
        "agent_lab",
        "The promoted configuration conflicts with the current agent or resource definitions.",
    )
    AGENT_LAB_PROMOTION_FORBIDDEN = (auto(), "agent_lab", "The caller may not promote this Lab configuration.")
    AGENT_LAB_PROMPT_BLOCK_CONFLICT = auto(), "agent_lab", "A promoted prompt block already exists on the source agent."
    AGENT_LAB_PROMPT_BLOCK_NOT_FOUND = (auto(), "agent_lab", "A prompt block selected for removal is unavailable.")
    AGENT_LAB_PROPOSED_CANDIDATE_REQUIRED = (
        auto(),
        "agent_lab",
        "The operation requires a proposed configuration rather than the original response.",
    )
    AGENT_LAB_RECOMMENDATION_APPROVAL_INVALID = (
        auto(),
        "agent_lab",
        "The recommendation cannot be approved with the supplied configuration.",
    )
    AGENT_LAB_RECOMMENDATION_ASSIGNMENTS_DUPLICATED = (
        auto(),
        "agent_lab",
        "The recommendation assigns a resource more than once.",
    )
    AGENT_LAB_RECOMMENDATION_CONFIG_INVALID = (
        auto(),
        "agent_lab",
        "The recommendation configuration violates the current agent contract.",
    )
    AGENT_LAB_RECOMMENDATION_ID_MISMATCH = (
        auto(),
        "agent_lab",
        "The recommendation identifier does not match the route.",
    )
    AGENT_LAB_RECOMMENDATION_MODELS_UNAVAILABLE = (
        auto(),
        "agent_lab",
        "No accessible models are available to generate recommendations.",
    )
    AGENT_LAB_RECOMMENDATION_NOT_EDITABLE = (auto(), "agent_lab", "The recommendation can no longer be edited.")
    AGENT_LAB_RECOMMENDATION_NOT_FOUND = (auto(), "agent_lab", "The requested recommendation does not exist.")
    AGENT_LAB_RECOMMENDATION_RESOURCE_NOT_FOUND = (
        auto(),
        "agent_lab",
        "The recommendation references unavailable resources.",
    )
    AGENT_LAB_RECOMMENDATION_REVISION_CONFLICT = (auto(), "agent_lab", "The recommendation changed since it was read.")
    AGENT_LAB_RECOMMENDATION_STATE_CONFLICT = (
        auto(),
        "agent_lab",
        "The recommendation's current state prevents this action.",
    )
    AGENT_LAB_RECORD_INVALID = (auto(), "agent_lab", "The stored Lab record is missing required data.")
    AGENT_LAB_REQUEST_KEY_CONFLICT = (auto(), "agent_lab", "The Lab request key belongs to another accepted prompt.")
    AGENT_LAB_RESPONSE_IDENTITIES_DUPLICATED = (
        auto(),
        "agent_lab",
        "The Lab comparison has duplicate response identities.",
    )
    AGENT_LAB_RESPONSE_NOT_COMPLETED = (auto(), "agent_lab", "Promotion requires a completed candidate response.")
    AGENT_LAB_RESPONSE_NOT_FOUND = (auto(), "agent_lab", "The requested Lab response does not exist.")
    AGENT_LAB_RUNTIME_SETTINGS_INVALID = (auto(), "agent_lab", "The candidate runtime settings cannot run in Lab.")
    AGENT_LAB_SAVED_EVALUATION_MISMATCH = (
        auto(),
        "agent_lab",
        "The evaluation belongs to a different saved agent configuration.",
    )
    AGENT_LAB_SAVED_MODEL_MISMATCH = (
        auto(),
        "agent_lab",
        "The persisted agent does not retain the validated model and reasoning settings.",
    )
    AGENT_LAB_SAVED_SOURCE_UNAVAILABLE = (
        auto(),
        "agent_lab",
        "The saved source must be reloaded before it can be copied.",
    )
    AGENT_LAB_SCORING_CONTRACT_CHANGED = (auto(), "agent_lab", "The scoring contract changed since validation.")
    AGENT_LAB_SEED_FORBIDDEN = (auto(), "agent_lab", "Only a signed-in user may seed Agent Lab from a response.")
    AGENT_LAB_SEED_REQUIRED = (
        auto(),
        "agent_lab",
        "The operation requires a Lab session seeded from an original response.",
    )
    AGENT_LAB_SESSION_INVALID = (auto(), "agent_lab", "The Lab session request is invalid.")
    AGENT_LAB_SESSION_NOT_FOUND = (auto(), "agent_lab", "The requested Lab session does not exist.")
    AGENT_LAB_SESSION_OWNER_MISSING = (auto(), "agent_lab", "The Lab session has no owner.")
    AGENT_LAB_SETTINGS_NOT_PERSISTABLE = (
        auto(),
        "agent_lab",
        "The candidate includes per-call settings that cannot be saved on an agent.",
    )
    AGENT_LAB_SKILL_SAVE_REQUIRED = (
        auto(),
        "agent_lab",
        "The skill draft must be saved before improving its agent in Lab.",
    )
    AGENT_LAB_SOURCE_AGENT_CHANGED = (auto(), "agent_lab", "The agent changed since the baseline evaluation.")
    AGENT_LAB_SOURCE_CANDIDATE_REQUIRED = (
        auto(),
        "agent_lab",
        "A seeded Lab experiment must retain its source agent candidate.",
    )
    AGENT_LAB_SOURCE_CHANGE_CONFLICT = (
        auto(),
        "agent_lab",
        "The source agent configuration conflicts with the saved Lab change.",
    )
    AGENT_LAB_SOURCE_CHANGE_FORBIDDEN = (
        auto(),
        "agent_lab",
        "The caller may not access or change the saved source change.",
    )
    AGENT_LAB_SOURCE_CHANGE_INVALID = (auto(), "agent_lab", "The retained source change is invalid.")
    AGENT_LAB_SOURCE_CHANGE_NOT_FOUND = (auto(), "agent_lab", "The requested Lab source change does not exist.")
    AGENT_LAB_SOURCE_CHANGE_ROLLED_BACK = (
        auto(),
        "agent_lab",
        "The source change was rolled back; validate the current configuration.",
    )
    AGENT_LAB_SOURCE_PROMPT_CONFIG_UNAVAILABLE = (
        auto(),
        "agent_lab",
        "The source agent prompt configuration is unavailable.",
    )
    AGENT_LAB_SOURCE_PROMPT_MISMATCH = (auto(), "agent_lab", "The selected source prompt did not trigger the response.")
    AGENT_LAB_SOURCE_PROMPT_TOO_LARGE = (auto(), "agent_lab", "The source prompt exceeds the Lab size limit.")
    AGENT_LAB_SOURCE_PROMPT_UNAVAILABLE = (auto(), "agent_lab", "The retained source prompt is unavailable.")
    AGENT_LAB_SOURCE_REPLAY_TOO_LARGE = (auto(), "agent_lab", "The source chat exceeds the Lab replay limits.")
    AGENT_LAB_SOURCE_RESPONSE_TOO_LARGE = (auto(), "agent_lab", "The source response exceeds the Lab size limit.")
    AGENT_LAB_SOURCE_RESPONSE_UNAVAILABLE = (
        auto(),
        "agent_lab",
        "The retained source response is unavailable or invalid.",
    )
    AGENT_LAB_SOURCE_TOOL_RESULTS_UNAVAILABLE = (auto(), "agent_lab", "The source tool results were not retained.")
    AGENT_LAB_TENANT_REQUIRED = (auto(), "agent_lab", "Generating Lab recommendations requires tenant context.")
    AGENT_LAB_VALIDATION_CANDIDATE_MISMATCH = (
        auto(),
        "agent_lab",
        "The selected evaluation configuration does not belong to the tested Lab candidate.",
    )
    AGENT_LAB_VALIDATION_CONFIG_INCONSISTENT = (
        auto(),
        "agent_lab",
        "The validation answers contain inconsistent configurations.",
    )
    AGENT_LAB_VALIDATION_COVERAGE_INCOMPLETE = (
        auto(),
        "agent_lab",
        "Validation must cover the original question set under the original judge settings.",
    )
    AGENT_LAB_VALIDATION_INCOMPLETE = (auto(), "agent_lab", "The validation evidence is incomplete.")
    AGENT_LAB_VALIDATION_JUDGE_MISMATCH = (
        auto(),
        "agent_lab",
        "Validation verdicts must use the original judge model, reasoning and versioned rubric.",
    )
    AGENT_LAB_VALIDATION_PROVENANCE_MISSING = (auto(), "agent_lab", "The question-set check lacks Lab provenance.")
    AGENT_LAB_VALIDATION_QUESTIONS_UNAVAILABLE = (
        auto(),
        "agent_lab",
        "The retained validation questions are unavailable or incomplete.",
    )
    AGENT_LAB_VALIDATION_QUESTION_SETS_DUPLICATED = (auto(), "agent_lab", "Validation requires distinct question sets.")
    AGENT_LAB_VALIDATION_VERDICT_INVALID = (auto(), "agent_lab", "The paired comparison contains an invalid verdict.")
    AGENT_LAB_VERSIONED_RUBRIC_REQUIRED = (
        auto(),
        "agent_lab",
        "The original judge rubric must be versioned for promotion.",
    )
    KNOWLEDGE_BASE_NOT_ASSIGNABLE = (auto(), "agent_lab", "A selected knowledge base cannot be assigned.")

    ADMIN_CREDENTIALS_INVALID = (auto(), "auth", "Admin credentials are invalid or expired.")
    ADMIN_PROVIDER_UNAVAILABLE = (auto(), "auth", "The admin authentication provider is unavailable.")
    ADMIN_TENANT_DENIED = (auto(), "auth", "The admin tenant mapping is not authorized.")
    ADMIN_TENANT_REQUIRED = (auto(), "auth", "An admin needs a verified tenant mapping.")
    AUTH_CHECK_REJECTED = (auto(), "auth", "An authentication or tenant check rejected the request.")
    AUTH_DEPENDENCY_UNAVAILABLE = (auto(), "auth", "An authentication dependency could not respond.")
    AUTH_SERVICE_CLAIMS_CONFLICT = (auto(), "auth", "Auth service principal claims contradict each other.")
    AUTH_SERVICE_PAYLOAD_INVALID = (auto(), "auth", "The auth service token payload is invalid.")
    AUTH_SERVICE_TOKEN_EXPIRED = (auto(), "auth", "The auth service token has expired.")
    AUTH_SERVICE_TOKEN_INVALID = (auto(), "auth", "The auth service token is invalid.")
    AUTH_SERVICE_UNCONFIGURED = (auto(), "auth", "Auth service token verification is not configured.")
    AUTH_SERVICE_VERIFICATION_UNAVAILABLE = (auto(), "auth", "Auth service verification failed temporarily.")
    BEARER_TOKEN_REQUIRED = (auto(), "auth", "The request requires a bearer token.")
    DELEGATED_SCOPE_REQUIRED = (auto(), "auth", "The delegated principal lacks a required scope.")
    DELEGATION_CLAIMS_INCOMPLETE = (auto(), "auth", "Delegated actor claims are incomplete.")
    DELEGATION_SCOPE_REQUIRED = (auto(), "auth", "The machine token lacks delegation scope.")
    DELEGATION_UNCONFIGURED = (auto(), "auth", "Machine delegation is not configured.")
    IDENTITY_HEADER_CONFLICT = (auto(), "auth", "Two forms of an identity header disagree.")
    IDENTITY_HEADER_INVALID = (auto(), "auth", "An identity header is empty or padded.")
    ISSUER_CONFIG_INVALID = (auto(), "auth", "The trusted issuer and audience settings are invalid.")
    LEGACY_MACHINE_AUTH_DISABLED = (auto(), "auth", "Direct legacy machine sign-in is disabled.")
    LEGACY_USER_AUTH_DISABLED = (auto(), "auth", "Direct legacy user sign-in is disabled.")
    MACHINE_ACTOR_FORBIDDEN = (auto(), "auth", "A machine credential that may act only as itself names a user actor.")
    MACHINE_PAYLOAD_INVALID = (auto(), "auth", "The machine token payload is invalid.")
    MACHINE_REEXCHANGE_REQUIRED = (auto(), "auth", "Machine sessions require a new exchange.")
    MACHINE_SCOPE_REQUIRED = (auto(), "auth", "The machine token lacks a required scope.")
    MACHINE_SUBJECT_MISMATCH = (auto(), "auth", "The declared user differs from the machine subject.")
    MACHINE_TENANT_MISMATCH = (auto(), "auth", "The machine tenant does not match the header.")
    MACHINE_TOKEN_EXPIRED = (auto(), "auth", "The machine token has expired.")
    MACHINE_TOKEN_FORBIDDEN = (auto(), "auth", "This request cannot use a machine token.")
    MACHINE_TOKEN_INVALID = (auto(), "auth", "The machine token is invalid.")
    MACHINE_TOKEN_REQUIRED = (auto(), "auth", "The token does not identify a machine.")
    MACHINE_VERIFICATION_UNAVAILABLE = (auto(), "auth", "Machine token verification failed temporarily.")
    PRINCIPAL_ID_INVALID = (auto(), "auth", "The authenticated principal identifier is invalid.")
    RUNTIME_AUTHORITY_INVALID = (auto(), "auth", "Runtime tenant authority is missing or stale.")
    RUNTIME_AUTH_FAILED = (auto(), "auth", "The runtime provider did not authenticate the caller.")
    RUNTIME_BUDGET_MISSING = (auto(), "auth", "The session lacks budget authority.")
    RUNTIME_CLIENT_INVALID = (auto(), "auth", "The session client identity is invalid.")
    RUNTIME_CONFIG_INVALID = (auto(), "auth", "Effective runtime settings violate their contract.")
    RUNTIME_GRANT_DENIED = (auto(), "auth", "The runtime scope or grants do not allow this request.")
    RUNTIME_IDENTITY_INVALID = (auto(), "auth", "The session identity is invalid.")
    RUNTIME_IDENTITY_MISSING = (auto(), "auth", "The session has no principal.")
    RUNTIME_PAYLOAD_INVALID = (auto(), "auth", "The runtime token payload is invalid.")
    RUNTIME_POLICY_BUDGET_INVALID = (auto(), "auth", "The runtime policy budget context is invalid.")
    RUNTIME_POLICY_BUDGET_MISSING = (auto(), "auth", "The runtime policy lacks budget context.")
    RUNTIME_PRINCIPAL_UNSUPPORTED = (auto(), "auth", "The runtime principal type is unsupported.")
    RUNTIME_PROVIDER_CLAIM_MISSING = (auto(), "auth", "The session lacks its principal provider.")
    RUNTIME_PROVIDER_MISSING = (auto(), "auth", "The runtime authentication provider is not registered.")
    RUNTIME_PROVIDER_UNAVAILABLE = (auto(), "auth", "The runtime authentication provider is unavailable.")
    RUNTIME_SCOPE_INVALID = (auto(), "auth", "Session scope authority is stale or invalid.")
    RUNTIME_SCOPE_MISSING = (auto(), "auth", "The session lacks scope authority.")
    RUNTIME_SCOPE_POLICY_INVALID = (auto(), "auth", "The session scope policy is missing or invalid.")
    RUNTIME_SCOPE_UNAVAILABLE = (auto(), "auth", "Runtime scope verification failed temporarily.")
    RUNTIME_SESSION_INVALID = (auto(), "auth", "The runtime session is stale or invalid.")
    RUNTIME_SESSION_PATH_INVALID = (auto(), "auth", "The runtime tenant or scope path is invalid.")
    RUNTIME_SESSION_REQUIRED = (auto(), "auth", "Refresh requires a live runtime session.")
    RUNTIME_SESSION_UNAVAILABLE = (auto(), "auth", "Runtime session context could not be resolved.")
    RUNTIME_SETTINGS_INVALID = (auto(), "auth", "Runtime session settings are invalid.")
    RUNTIME_SUBJECT_MISMATCH = (auto(), "auth", "The session user differs from its signed identity.")
    RUNTIME_TENANT_CHANGED = (auto(), "auth", "Session tenant authority changed.")
    RUNTIME_TENANT_MISSING = (auto(), "auth", "The runtime token lacks its tenant claim.")
    RUNTIME_TOKEN_EXPIRED = (auto(), "auth", "The runtime session token has expired.")
    RUNTIME_TOKEN_INVALID = (auto(), "auth", "The runtime session token is invalid.")
    RUNTIME_VERIFICATION_UNAVAILABLE = (auto(), "auth", "Session verification failed temporarily.")
    RUNTIME_VERIFIER_UNCONFIGURED = (auto(), "auth", "Runtime token verification is not configured.")
    SCOPE_HEADERS_INCOMPLETE = (auto(), "auth", "Supply all required scope headers.")
    SCOPE_HEADERS_INVALID = (auto(), "auth", "The selected scope headers are invalid.")
    SCOPE_RESOLVER_UNAVAILABLE = (auto(), "auth", "The scope resolver is temporarily unavailable.")
    TENANT_CONTEXT_UNAVAILABLE = (auto(), "auth", "Tenant context initialization failed.")
    TENANT_IDENTITY_INVALID = (auto(), "auth", "The authenticated tenant identity is invalid.")
    TENANT_MAPPER_MISSING = (auto(), "auth", "The selected scope cannot map tenants.")
    TENANT_MAPPER_UNAVAILABLE = (auto(), "auth", "The tenant mapping provider is unavailable.")
    TENANT_MAPPING_INVALID = (auto(), "auth", "The principal has an invalid tenant mapping.")
    TENANT_MAPPING_MISMATCH = (auto(), "auth", "The requested tenant differs from the verified mapping.")
    TENANT_MAPPING_MISSING = (auto(), "auth", "The account has no associated tenant.")
    TENANT_OVERRIDE_DENIED = (auto(), "auth", "This scope does not allow the requested tenant.")
    TENANT_OVERRIDE_INVALID = (auto(), "auth", "The requested tenant override is invalid.")
    TENANT_OVERRIDE_SCOPE_REQUIRED = (auto(), "auth", "Tenant override requires scope headers.")
    TOKEN_ISSUER_INVALID = (auto(), "auth", "The token lacks a trusted issuer.")
    TOKEN_PAYLOAD_INVALID = (auto(), "auth", "The token payload is not an object.")
    TOKEN_TENANT_MISSING = (auto(), "auth", "The token lacks a required tenant claim.")
    TOKEN_TRUST_MISSING = (auto(), "auth", "No trust entry is configured for this token type.")
    TOKEN_USE_UNSUPPORTED = (auto(), "auth", "The auth service token use is unsupported.")
    USER_CLAIM_INVALID = (auto(), "auth", "The user identity claim is not an object.")
    USER_PAYLOAD_INVALID = (auto(), "auth", "The user token payload is invalid.")
    USER_PRINCIPAL_REQUIRED = (auto(), "auth", "This operation requires a user principal.")
    USER_TOKEN_EXPIRED = (auto(), "auth", "The user token has expired.")
    USER_TOKEN_INVALID = (auto(), "auth", "The user token is invalid.")
    USER_VERIFICATION_UNAVAILABLE = (auto(), "auth", "User token verification failed temporarily.")

    ACTIVE_CALL_NOT_FOUND = (auto(), "cancellation", "No active call matches the requested identifier.")
    ADMIN_RUN_FILTER_INVALID = (auto(), "batches", "The run listing filters are invalid.")
    ADMISSION_DIAGNOSTICS_INVALID = (auto(), "usage", "The diagnostics query is invalid.")
    ADMISSION_DIAGNOSTICS_UNAVAILABLE = (auto(), "usage", "Admission diagnostics cannot reach the authority.")
    AGENT_ADMIN_REQUIRED = (auto(), "agents", "This agent requires tenant admin access.")
    AGENT_CATALOG_DENIED = (auto(), "agents", "The caller cannot access a referenced catalog item.")
    AGENT_CHAT_FAILED = (auto(), "agents", "Agent chat execution failed.")
    AGENT_DATABASE_ID_INVALID = (auto(), "catalog", "The stored agent identifier is not canonical.")
    AGENT_EXPORT_SCOPE_DENIED = (auto(), "agents", "An agent knowledge base is outside the export scope.")
    AGENT_ID_REQUIRED = (auto(), "agents", "An agent identifier is required.")
    AGENT_LAB_CANDIDATE_CHAT_REQUIRED = (auto(), "agents", "The turn needs a candidate conversation.")
    AGENT_LAB_CANDIDATE_RUNNING = (auto(), "agent_lab", "The candidate is still running.")
    AGENT_LAB_CONVERSATION_CHANGED = (auto(), "agent_lab", "The candidate conversation changed.")
    AGENT_LAB_CREATION_REQUIRED = (auto(), "agents", "Create this conversation through Agent Lab.")
    AGENT_LAB_METADATA_INVALID = (auto(), "agent_lab", "Conversation metadata for Agent Lab is malformed.")
    AGENT_LAB_PROMPT_UNAVAILABLE = (auto(), "agent_lab", "The experiment prompt is unavailable.")
    AGENT_LAB_RESPONSE_CHANGED = (auto(), "agent_lab", "The response changed before the write.")
    AGENT_NOT_CHAT_ROOT = (auto(), "agents", "The agent cannot serve as a chat root.")
    AGENT_USE_DENIED = (auto(), "agents", "The caller cannot use this agent.")
    APPROVAL_CANCEL_DENIED = (auto(), "approvals", "The caller cannot cancel this approval.")
    APPROVAL_NOT_FOUND = (auto(), "approvals", "The requested approval was not found.")
    APPROVAL_ORPHANED = (auto(), "approvals", "The approval no longer has an active owner.")
    APPROVAL_POLICY_CONFLICT = (auto(), "tools", "A tool has conflicting approval policies.")
    APPROVAL_POLICY_FORBIDDEN = (auto(), "tools", "Only trusted workflows can set approval policies.")
    APPROVAL_RESOLUTION_PENDING = (auto(), "approvals", "The approval decision could not be confirmed yet.")
    APPROVAL_RESOLVED = (auto(), "approvals", "The approval is no longer open for a decision.")
    APPROVAL_RESPONSE_DENIED = (auto(), "approvals", "The caller cannot answer this approval.")
    APPROVAL_RESPONSE_INVALID = (auto(), "approvals", "The approval status or arguments are invalid.")
    APPROVAL_STATISTICS_MISSING = (auto(), "approvals", "No approval statistics exist for this tool.")
    APPROVAL_SUMMARY_UNAVAILABLE = (auto(), "approvals", "The approval dashboard summary is unavailable.")
    APPROVAL_TOOLS_UNKNOWN = (auto(), "approvals", "An approval policy references unknown tools.")
    APPROVAL_TOOL_DISABLED = (auto(), "tools", "The approval policy names a disabled tool.")
    APPROVAL_VIEW_DENIED = (auto(), "approvals", "The caller cannot view this approval.")
    ARTIFACT_ACTION_CONFLICT = (auto(), "artifacts", "The action conflicts with current artifact state.")
    ARTIFACT_ACTION_FAILED = (auto(), "artifacts", "The artifact action failed.")
    ARTIFACT_ACTION_INPUT_INVALID = (auto(), "artifacts", "The tool action input is invalid.")
    ARTIFACT_ACTION_MISCONFIGURED = (auto(), "artifacts", "The action configuration is invalid.")
    ARTIFACT_ACTION_UNAVAILABLE = (auto(), "artifacts", "The artifact action could not be prepared.")
    ARTIFACT_ACTION_UNDECLARED = (auto(), "artifacts", "The artifact type does not declare this event.")
    ARTIFACT_BUDGET_UNAVAILABLE = (auto(), "artifacts", "The follow-up lacks budget context.")
    ARTIFACT_CONTENT_CONFLICT = (auto(), "artifacts", "The artifact changed before the write.")
    ARTIFACT_CONTENT_FORBIDDEN = (auto(), "artifacts", "The update changes protected content fields.")
    ARTIFACT_CONTENT_INVALID = (auto(), "artifacts", "The content violates the artifact schema.")
    ARTIFACT_CONVERSION_FAILED = (auto(), "artifacts", "Artifact export conversion failed.")
    ARTIFACT_DISCARD_AMBIGUOUS = (auto(), "artifacts", "The discard configuration is ambiguous.")
    ARTIFACT_DISCARD_UNSUPPORTED = (auto(), "artifacts", "The artifact does not support reviewed discard.")
    ARTIFACT_EXPECTED_JSON_INVALID = (auto(), "artifacts", "Expected content is not valid JSON.")
    ARTIFACT_EXPECTED_SHAPE_INVALID = (auto(), "artifacts", "Expected content is not canonical.")
    ARTIFACT_FORM_INVALID = (auto(), "artifacts", "The submitted form response is invalid.")
    ARTIFACT_IMAGE_UNSUPPORTED = (auto(), "attachments", "The image must be PNG, JPEG or WebP.")
    ARTIFACT_NOT_FOUND = (auto(), "artifacts", "The artifact does not exist or is not visible.")
    ARTIFACT_STATE_INVALID = (auto(), "artifacts", "The artifact state failed validation.")
    ARTIFACT_STATE_KEYS_FORBIDDEN = (auto(), "artifacts", "The update changes protected state fields.")
    ARTIFACT_SUMMARY_INVALID = (auto(), "artifacts", "The action summary failed validation.")
    ARTIFACT_TOOL_ACTION_REQUIRED = (auto(), "artifacts", "The selected action has no backing tool.")
    ARTIFACT_TOOL_FAILED = (auto(), "artifacts", "The tool executing the artifact action failed.")
    ARTIFACT_TYPE_ADMIN_REQUIRED = (auto(), "artifacts", "Artifact type changes require admin access.")
    ARTIFACT_TYPE_CHANGED = (auto(), "artifacts", "The artifact type changed during the edit.")
    ARTIFACT_TYPE_MISMATCH = (auto(), "artifacts", "The artifact has a different type.")
    ARTIFACT_TYPE_SCOPE_MISMATCH = (auto(), "artifacts", "Edit the artifact type in its creation scope.")
    ARTIFACT_TYPE_UNREGISTERED = (auto(), "artifacts", "The tenant has no registration for this type.")
    ARTIFACT_VIEW_DENIED = (auto(), "artifacts", "The caller cannot use this artifact viewer.")
    ARTIFACT_VIEW_EXPIRED = (auto(), "artifacts", "The artifact viewer expired.")
    ARTIFACT_VIEW_REQUEST_CLOSED = (auto(), "artifacts", "The view request expired or was answered.")
    ARTIFACT_VIEW_STATE_INVALID = (auto(), "artifacts", "The artifact viewer state is invalid.")
    ATTACHMENT_ACCESS_DENIED = (auto(), "attachments", "The artifact does not grant attachment access.")
    ATTACHMENT_AGENT_MISMATCH = (auto(), "attachments", "The attachment belongs to another agent.")
    ATTACHMENT_CONVERSATION_INVALID = (auto(), "attachments", "The conversation identifier is invalid.")
    ATTACHMENT_CONVERSATION_REQUIRED = (auto(), "attachments", "The upload requires a conversation.")
    ATTACHMENT_DELETE_FAILED = (auto(), "attachments", "Attachment deletion failed.")
    ATTACHMENT_FILE_ID_INVALID = (auto(), "attachments", "The file identifier is not a canonical UUID.")
    ATTACHMENT_ID_PADDED = (auto(), "attachments", "An attachment identifier contains outer whitespace.")
    ATTACHMENT_ID_REQUIRED = (auto(), "attachments", "A required attachment identifier is missing.")
    ATTACHMENT_KEY_MISSING = (auto(), "attachments", "The attachment lacks a storage key.")
    ATTACHMENT_LINK_FAILED = (auto(), "conversations", "The message could not link its attachments.")
    ATTACHMENT_METADATA_INVALID = (auto(), "attachments", "Stored attachment metadata is invalid.")
    ATTACHMENT_NAME_INVALID = (auto(), "attachments", "The filename contains invalid characters.")
    ATTACHMENT_NAME_REQUIRED = (auto(), "attachments", "Uploads need a filename.")
    ATTACHMENT_READ_INVALID = (auto(), "attachments", "The attachment contents cannot be read as requested.")
    ATTACHMENT_REFERENCE_INVALID = (auto(), "conversations", "Attachment reference metadata is invalid.")
    ATTACHMENT_SIZE_INVALID = (auto(), "attachments", "The requested size category is invalid.")
    ATTACHMENT_SOURCE_INVALID = (auto(), "attachments", "The attachment source is invalid or unsupported.")
    ATTACHMENT_STORAGE_LIMIT_REACHED = (
        auto(),
        "attachments",
        "A chat-only member stores the most attachments allowed.",
    )
    ATTACHMENT_TOO_LARGE = (auto(), "attachments", "The attachment exceeds the upload limit.")
    ATTACHMENT_TYPE_UNSUPPORTED = (auto(), "attachments", "The upload file type is unsupported.")
    ATTACHMENT_UPLOAD_INVALID = (auto(), "attachments", "The upload failed attachment validation.")
    BACKGROUND_TASK_NOT_FOUND = (auto(), "cancellation", "The background task was not found.")
    BATCH_BUDGET_MISMATCH = (auto(), "batches", "The existing job has a different budget context.")
    BATCH_BUDGET_UNAVAILABLE = (auto(), "batches", "Budget context is unavailable for this batch.")
    BATCH_CANCEL_CONFLICT = (auto(), "batches", "The current batch state prevents cancellation.")
    BATCH_CANCEL_FAILED = (auto(), "batches", "The provider could not cancel the batch.")
    BATCH_CATEGORIES_INVALID = (auto(), "batches", "Runtime categories must be a JSON object.")
    BATCH_CONFIG_MISSING = (auto(), "batches", "The stored request configuration is missing.")
    BATCH_DELETE_CONFLICT = (auto(), "batches", "The batch cannot be deleted in its current state.")
    BATCH_FIELDS_INVALID = (auto(), "batches", "Batch fields must be a JSON array.")
    BATCH_FILE_EMPTY = (auto(), "batches", "The file contains no batch items.")
    BATCH_FILE_INVALID = (auto(), "batches", "The uploaded batch file cannot be parsed.")
    BATCH_FILE_UNSUPPORTED = (auto(), "batches", "This batch file format is unsupported.")
    BATCH_JOB_NOT_FOUND = (auto(), "batches", "The requested batch job was not found.")
    BATCH_LOOKUP_FAILED = (auto(), "batches", "The provider could not return the batch for recovery.")
    BATCH_NO_FAILED_ITEMS = (auto(), "batches", "The batch has no failed items to retry.")
    BATCH_POLICY_MISMATCH = (auto(), "batches", "The existing job used a different model policy.")
    BATCH_RECOVERY_CONFLICT = (auto(), "batches", "Recovery conflicts with the provider batch state.")
    BATCH_RECOVERY_INVALID = (auto(), "batches", "The provider batch recovery request is invalid.")
    BATCH_RECOVERY_NOT_FOUND = (auto(), "batches", "The provider batch recovery was not found.")
    BATCH_RESPONSE_FORMAT_INVALID = (auto(), "batches", "The batch response format is not valid JSON.")
    BATCH_RETRY_CONFLICT = (auto(), "batches", "The batch cannot be retried in its current state.")
    BATCH_SCOPE_MISMATCH = (auto(), "batches", "The existing job used a different runtime scope.")
    BATCH_SUBMISSION_INVALID = (auto(), "batches", "The provider batch submission was rejected.")
    BATCH_SUBMISSION_UNKNOWN = (auto(), "batches", "Resolve the provider submission before retrying.")
    BATCH_TEMPERATURE_INVALID = (auto(), "batches", "The temperature is outside the model range.")
    BEDROCK_DISCOVERY_FAILED = (auto(), "llm", "Bedrock model discovery failed.")
    BLOCKING_TOOL_REQUIRED = (auto(), "agents", "Direct tools require blocking execution.")
    BOT_BUDGET_TENANT_MISMATCH = (auto(), "budget", "The bot budget belongs to another tenant.")
    BRAND_ASSETS_INVALID = (auto(), "branding", "The submitted brand assets are invalid.")
    BRAND_GENERATION_CONFLICT = (auto(), "branding", "Brand generation conflicts with the current profile.")
    BRAND_GENERATION_FAILED = (auto(), "branding", "The provider failed to generate the brand profile.")
    BRAND_GENERATION_INVALID = (auto(), "branding", "Brand generation input is invalid.")
    BUDGET_ACTIVATION_REQUIRED = (auto(), "budget", "No budget authority is enrolled this month.")
    BUDGET_ACTIVATION_UNAVAILABLE = (auto(), "budget", "The authority cannot activate the budget.")
    BUDGET_FLAG_INVALID = (auto(), "budget", "The user budget flag must be boolean.")
    BUDGET_NOT_PROVISIONED = (auto(), "usage", "The budget policy has not been provisioned.")
    BUDGET_POLICY_CONFLICT = (auto(), "budget", "Budget policy changed or conflicts with current state.")
    BUDGET_POLICY_NOT_FOUND = (auto(), "budget", "The active budget policy was not found.")
    BUDGET_PROVISIONING_PENDING = (auto(), "budget", "Budget policy provisioning is incomplete.")
    BUDGET_REPORTING_DENIED = (auto(), "budget", "The reporting scope is invalid or unauthorized.")
    BUDGET_REPORTING_UNAVAILABLE = (auto(), "budget", "Budget reporting authorization is unavailable.")
    BUDGET_SCOPE_DENIED = (auto(), "scopes", "The budget scope is invalid or unauthorized.")
    BUDGET_SCOPE_UNAVAILABLE = (auto(), "scopes", "The budget scope could not be resolved.")
    BUDGET_SYNC_PENDING = (auto(), "budget", "The policy was saved but admission must synchronize.")
    BUDGET_USAGE_UNAVAILABLE = (auto(), "budget", "Usage is unavailable during budget synchronization.")
    BUDGET_USER_INVALID = (auto(), "budget", "The budget user identifier is padded.")
    BUDGET_USER_REQUIRED = (auto(), "budget", "A user budget needs a user identifier.")
    CALLBACK_REGISTRATION_FAILED = (auto(), "agents", "The completion callback could not be registered.")
    CALLBACK_RUN_UNAVAILABLE = (auto(), "agents", "The run could not be recorded for its callback.")
    CALL_ID_IN_USE = (auto(), "agents", "Another active call has this identifier.")
    CANCELLATION_DELIVERY_UNAVAILABLE = (auto(), "cancellation", "The stop signal could not be delivered.")
    CANCELLATION_REGISTRATION_FAILED = (auto(), "agents", "Durable cancellation registration failed.")
    CANCELLATION_UNCONFIRMED = (auto(), "cancellation", "The previous turn may still be running.")
    CANCELLATION_VISIBILITY_UNAVAILABLE = (auto(), "agents", "Durable cancellation state cannot be read.")
    CANCEL_EVIDENCE_UNAVAILABLE = (auto(), "cancellation", "Retained cancellation evidence is unavailable.")
    CANCEL_IDENTITY_MISSING = (auto(), "cancellation", "The caller lacks a client execution identity.")
    CANCEL_SCOPE_NOT_FOUND = (auto(), "cancellation", "The client cancellation scope was not found.")
    CANCEL_SCOPE_UNAVAILABLE = (auto(), "cancellation", "Client cancellation scope could not be prepared.")
    CANCEL_STATE_UNAVAILABLE = (auto(), "cancellation", "Client cancellation state cannot be read.")
    CHART_PNG_REQUIRED = (auto(), "attachments", "A chart PNG upload requires a PNG file.")
    CHAT_ATTACHMENTS_INVALID = (auto(), "conversations", "No valid chat attachments were found.")
    CHAT_PREPARATION_TIMEOUT = (auto(), "conversations", "A required chat preparation step timed out.")
    COMPRESSION_IN_PROGRESS = (auto(), "conversations", "Chat history summarization is already running.")
    CONNECTION_MEMBER_REQUIRED = (auto(), "agents", "Connections require a signed-in member.")
    CONVERSATION_AGENT_MISSING = (auto(), "conversations", "The conversation lacks a root agent.")
    CONVERSATION_CURSOR_INVALID = (auto(), "conversations", "The conversation cursor does not match this query.")
    CONVERSATION_SCOPE_UNSUPPORTED = (auto(), "scopes", "The conversation scope type is unsupported.")
    COST_COVERAGE_REFRESHING = (auto(), "budget", "Cost coverage is refreshing.")
    COST_REPORT_TIMEOUT = (auto(), "budget", "Cost reporting exceeded its deadline.")
    COUNCIL_DEFAULT_INVALID = (auto(), "llm", "The council default is invalid.")
    DECISION_INBOX_DISABLED = auto(), "decision_requests", "The personal decision inbox is disabled."
    DECISION_REQUEST_NOT_FOUND = auto(), "decision_requests", "The decision is missing or inaccessible."
    DECISION_REQUEST_CONFLICT = auto(), "decision_requests", "The decision is closed or this key is already in use."
    DECISION_REQUEST_UNAVAILABLE = auto(), "decision_requests", "The decision inbox is temporarily unavailable."
    DECISION_REQUEST_INVALID = auto(), "decision_requests", "The answer, action, or listing position is invalid."
    DECISION_REQUEST_LIMIT_EXCEEDED = auto(), "decision_requests", "The user reached a decision creation limit."
    DECISION_REQUEST_FORBIDDEN = auto(), "decision_requests", "The caller cannot use the personal inbox."
    DECISION_CONFLICT = (auto(), "llm", "The decision request conflicts with an existing operation.")
    DECISION_DEFAULT_INVALID = (auto(), "llm", "The decision model default is invalid.")
    DECISION_INVALID = (auto(), "llm", "The decision evaluation request is invalid.")
    DECISION_NOT_FOUND = (auto(), "llm", "The decision operation was not found.")
    DECISION_RETRY_CONFLICT = (auto(), "llm", "The current decision state prevents retry.")
    DECISION_RETRY_INVALID = (auto(), "llm", "The decision retry request is invalid.")
    DELEGATION_BINDING_CONFLICT = (auto(), "agents", "The event binding cannot accept this change.")
    DELEGATION_BINDING_NOT_FOUND = (auto(), "agents", "The delegation event binding is missing.")
    DELEGATION_CANCEL_UNAVAILABLE = (auto(), "agents", "The event binding cannot be cancelled.")
    DELEGATION_DELIVERY_UNAVAILABLE = (auto(), "agents", "The delegation event cannot be delivered.")
    DELEGATION_STATE_UNAVAILABLE = (auto(), "agents", "Delegation event state cannot be read.")
    DIRECT_RETRY_UNSUPPORTED = (auto(), "agents", "Failed turns can only be retried through chat.")
    DIRECT_RUN_UNAVAILABLE = (auto(), "agents", "Persisted execution requires a durable run.")
    DIRECT_TOOL_FAILED = (auto(), "agents", "Direct tool execution failed.")
    DISPATCH_CANCELLED = (auto(), "agents", "Execution was cancelled before dispatch.")
    DOMAIN_ACCESS_DENIED = (auto(), "core", "The caller cannot perform this domain operation.")
    DOMAIN_CAPACITY = (auto(), "core", "The operation exceeded its capacity limit.")
    DOMAIN_CONFLICT = (auto(), "core", "The operation conflicts with current domain state.")
    DOMAIN_INVALID_REQUEST = (auto(), "core", "The domain operation rejected its input.")
    DOMAIN_NOT_FOUND = (auto(), "core", "The domain operation could not find its target.")
    DOMAIN_UNAVAILABLE = (auto(), "core", "The requested domain operation is unavailable.")
    DOMAIN_VALIDATION = (auto(), "core", "The domain operation failed validation.")
    DUPLICATE_KNOWLEDGE_BASE = (auto(), "catalog", "A knowledge base appears more than once.")
    EMBEDDING_AVAILABILITY_INVALID = (auto(), "llm", "The embedding model settings are invalid.")
    EVALUATION_BUDGET_EXCEEDED = (auto(), "evals", "The bulk action exceeds its remaining budget.")
    EVALUATION_BUDGET_UNAVAILABLE = (auto(), "evals", "Evaluation budget headroom cannot be read.")
    EVALUATION_CANCEL_REQUIRED = (auto(), "batches", "Cancel this run through the evaluation API.")
    EVALUATION_QUESTIONS_CHANGED = (auto(), "evals", "Lab comparisons need the tested questions.")
    EVALUATION_QUESTION_SETS_CHANGED = (auto(), "evals", "A rerun must use the original question sets.")
    EVALUATION_QUESTION_SET_DENIED = (auto(), "evals", "The caller cannot edit this question set.")
    EVALUATION_SNAPSHOT_INVALID = (auto(), "evals", "The retained questions no longer meet the contract.")
    EVALUATION_SOURCE_CONFIG_REQUIRED = (auto(), "evals", "Select the source draft for model comparison.")
    EVALUATION_TOOL_MOCKS_INVALID = (auto(), "evals", "The question tool mocks are invalid.")
    EXECUTION_STOPPING = (auto(), "agents", "Cancellation was requested for this execution.")
    EXPERIMENT_CHAT_REQUIRED = (auto(), "agents", "The turn needs an experiment-owned conversation.")
    EXPORT_SHEET_UNSUPPORTED = (auto(), "artifacts", "Only spreadsheet CSV exports accept a sheet name.")
    EXTERNAL_PROVIDER_UNSUPPORTED = (auto(), "llm", "Manage external providers through integrations.")
    GOAL_CALLBACK_UNAVAILABLE = (auto(), "agents", "The goal continuation could not be queued.")
    GUARDRAIL_ADMIN_REQUIRED = (auto(), "catalog", "Guardrail changes require admin access.")
    GUARDRAIL_DELETE_DENIED = (auto(), "catalog", "The caller cannot delete this guardrail.")
    HELPER_MODELS_INVALID = (auto(), "llm", "The helper model selection is invalid.")
    IMAGE_DEFAULT_INVALID = (auto(), "llm", "The image generation default is invalid.")
    INTEGRATION_ASSIGNMENT_DENIED = (auto(), "catalog", "The caller cannot assign this integration.")
    INTEGRATION_STATE_DENIED = (auto(), "catalog", "The caller cannot inspect integration state.")
    INVALID_CHAT_CONFIGURATION_CHANGE = (auto(), "conversations", "The chat configuration change is invalid.")
    LLM_AGENT_ID_INVALID = (auto(), "llm", "The model request agent identifier is invalid.")
    LLM_CONFIGURATION_INVALID = (auto(), "llm", "The model configuration is invalid.")
    LLM_CONFIGURATION_NOT_FOUND = (auto(), "llm", "The model configuration was not found.")
    LLM_DELETE_INVALID = (auto(), "llm", "The model configuration deletion is invalid.")
    LLM_KEY_MODE_INVALID = (auto(), "llm", "The model key mode is invalid.")
    LLM_KEY_REQUIRED = (auto(), "llm", "A new model configuration requires an API key.")
    LLM_KEY_RESOLUTION_FAILED = (auto(), "llm", "The provider API key could not be resolved.")
    LLM_REQUEST_FAILED = (auto(), "llm", "The language model request failed.")
    LLM_SERVICE_UNAVAILABLE = (auto(), "llm", "The language model service is unavailable.")
    MACHINE_PRINCIPAL_REQUIRED = (auto(), "auth", "A machine principal is required.")
    MAIN_AGENT_UNAVAILABLE = (auto(), "agents", "The main agent is unavailable.")
    MARKDOWN_MISSING = (auto(), "artifacts", "The artifact has no Markdown to export.")
    MCP_CONNECTION_DENIED = (auto(), "agents", "This sign-in cannot manage MCP connections.")
    MCP_CONNECTION_NOT_FOUND = (auto(), "agents", "The requested MCP connection is missing.")
    MCP_EXPOSURE_NOT_FOUND = (auto(), "agents", "The requested MCP server exposure is missing.")
    MCP_SERVER_ACCESS_DENIED = (auto(), "catalog", "The caller lacks MCP server permissions.")
    MENTION_TYPE_ADMIN_REQUIRED = (auto(), "catalog", "Mention type changes require admin access.")
    MODEL_ACCESS_DENIED = (auto(), "llm", "Model access requires a permitted non-delegated user.")
    MODEL_ACCESS_REFERENCED = (auto(), "llm", "Agents still reference the selected models.")
    MODEL_ACCESS_UNAVAILABLE = (auto(), "llm", "Model access cannot be verified right now.")
    MODEL_AVAILABILITY_INVALID = (auto(), "llm", "The model availability settings are invalid.")
    MODEL_CAPABILITY_ERROR = (auto(), "llm", "The model cannot support the requested capabilities.")
    MODEL_DISCOVERY_UNSUPPORTED = (auto(), "llm", "This provider does not support model discovery.")
    MODEL_OPTIONS_INVALID = (auto(), "llm", "The model options request is invalid.")
    MODEL_OUTPUT_LIMIT_MISSING = (auto(), "llm", "The model output limit is unavailable.")
    MODEL_SETTINGS_UNAVAILABLE = (auto(), "llm", "Saved model access settings cannot be read.")
    MODEL_TOP_P_INVALID = (auto(), "llm", "The requested top_p is invalid for this model.")
    OUTBOX_ENTRY_NOT_FOUND = (auto(), "jobs", "The requested outbox entry was not found.")
    OUTBOX_RETRY_CONFLICT = (auto(), "jobs", "The outbox entry cannot be retried in its current state.")
    OUTBOX_RETRY_INVALID = (auto(), "jobs", "The outbox retry request is invalid.")
    PLAN_OPERATION_INVALID = (auto(), "artifacts", "The requested plan edit is invalid.")
    PLAN_REVISION_CONFLICT = (auto(), "artifacts", "The plan changed during the edit.")
    PLAN_STEP_MISSING = (auto(), "artifacts", "The targeted step is no longer in the plan.")
    PODCAST_CONTENT_INVALID = (auto(), "artifacts", "The podcast artifact content is invalid.")
    PODCAST_LANGUAGE_INVALID = (auto(), "artifacts", "The podcast language is unsupported.")
    PODCAST_PROGRESS_INVALID = (auto(), "artifacts", "Podcast progress violates its contract.")
    PODCAST_REGENERATION_FAILED = (auto(), "artifacts", "Podcast audio could not be regenerated.")
    PODCAST_SEGMENT_INVALID = (auto(), "artifacts", "A transcript segment is invalid.")
    PODCAST_TOOL_FAILED = (auto(), "artifacts", "The podcast audio tool rejected or failed the request.")
    PODCAST_TRANSCRIPT_REQUIRED = (auto(), "artifacts", "Regenerating audio requires a transcript.")
    PODCAST_VOICE_UNSUPPORTED = (auto(), "artifacts", "Only built-in voices support previews.")
    PREAUTHORIZATION_FORBIDDEN = (auto(), "tools", "Only trusted workflows can preauthorize tools.")
    PREWARM_UNSUPPORTED = (auto(), "agents", "The model provider cannot prewarm prompts.")
    PROMPT_BLOCK_SCOPE_MISMATCH = (auto(), "catalog", "Edit the shared block at its creation scope.")
    PROMPT_BLOCK_TENANT_REQUIRED = (auto(), "catalog", "Built-in shared blocks require tenant scope.")
    QUESTION_CLOSED = (auto(), "approvals", "The question is missing, expired or already answered.")
    QUESTION_RESPONSE_DENIED = (auto(), "approvals", "The caller cannot answer this question.")
    QUESTION_RESPONSE_INVALID = (auto(), "approvals", "The question response is invalid.")
    RECOMMENDATION_CANDIDATES_REQUIRED = (auto(), "llm", "Recommendations need at least two candidates.")
    RECOMMENDATION_CHOICES_MISSING = (auto(), "llm", "The model returned no recommendation choices.")
    RECOMMENDATION_EMPTY = (auto(), "llm", "The model returned an empty recommendation.")
    RECOMMENDATION_INDEX_INVALID = (auto(), "llm", "The recommended candidate index is out of range.")
    RECOMMENDATION_INVALID = (auto(), "llm", "The recommendation failed schema validation.")
    RECOMMENDATION_JSON_INVALID = (auto(), "llm", "The recommendation was not valid JSON.")
    REGENERATION_ID_REUSED = (auto(), "conversations", "Regeneration requires a new message identifier.")
    REGENERATION_TARGET_INVALID = (auto(), "conversations", "Only user messages can be regenerated.")
    RESOURCE_SCOPE_REQUIRED = (auto(), "auth", "The machine lacks a required resource scope.")
    RUNTIME_ASSIGNMENT_DENIED = (auto(), "catalog", "Sessions cannot change agent integrations.")
    RUNTIME_POLICY_UNAVAILABLE = (auto(), "agents", "The selected runtime policy could not be resolved.")
    RUNTIME_RESOURCES_DENIED = (auto(), "agents", "The requested resources violate runtime policy.")
    RUNTIME_RESOURCE_WRITE_DENIED = (auto(), "auth", "A runtime session cannot modify resource definitions.")
    RUNTIME_SCOPE_OVERRIDE_DENIED = (auto(), "conversations", "Headers cannot change session scope.")
    RUN_CANCEL_DENIED = (auto(), "cancellation", "The caller cannot cancel this conversation run.")
    RUN_CANCEL_HANDLE_MISSING = (auto(), "cancellation", "The run lacks a cancellation handle.")
    RUN_OWNER_MISSING = (auto(), "cancellation", "Cancellation requires a run owner.")
    RUN_TARGET_AMBIGUOUS = (auto(), "cancellation", "Multiple runs match the cancellation target.")
    SCHEDULE_ACTIVATION_FAILED = (auto(), "jobs", "The job could not be activated.")
    SCHEDULE_FILTER_INVALID = (auto(), "jobs", "The scheduled job filters are invalid.")
    SCHEDULE_LIST_FAILED = (auto(), "jobs", "Scheduled jobs could not be listed.")
    SCHEDULE_NOT_FOUND = (auto(), "jobs", "The scheduled job was not found.")
    SCOPE_ACCOUNT_MISMATCH = (auto(), "scopes", "The selected scope belongs to another account.")
    SCOPE_ACCOUNT_REQUIRED = (auto(), "scopes", "Selecting a scope requires a signed account claim.")
    SCOPE_TENANT_MISMATCH = (auto(), "auth", "The scope is not mapped to the authenticated tenant.")
    SELECTED_SCOPE_DENIED = (auto(), "scopes", "The selected scope is invalid or unauthorized.")
    SKILL_ADMIN_REQUIRED = (auto(), "catalog", "Skill changes require admin access.")
    SKILL_PREVIEW_CHAT_REQUIRED = (auto(), "agents", "Skill preview needs its private draft conversation.")
    SKILL_SCOPE_MISMATCH = (auto(), "catalog", "Edit the skill in its creation scope.")
    SKILL_USAGE_FAILED = (auto(), "usage", "Skill usage could not be loaded.")
    SLACK_ACCEPT_TIMEOUT = (auto(), "slack", "The Slack request could not be accepted in time.")
    SLACK_APP_MISMATCH = (auto(), "slack", "The Slack application identity does not match the bot.")
    SLACK_BOT_INVALID = (auto(), "slack", "The Slack bot settings are invalid.")
    SLACK_BOT_NOT_FOUND = (auto(), "slack", "The requested Slack bot was not found.")
    SLACK_CALLBACK_NOT_FOUND = (auto(), "slack", "The tenant callback route was not found.")
    SLACK_CHALLENGE_MISSING = (auto(), "slack", "Slack URL verification requires a challenge.")
    SLACK_COMMAND_INVALID = (auto(), "slack", "The Slack command is invalid.")
    SLACK_COMMAND_MISSING = (auto(), "slack", "This bot does not configure the requested command.")
    SLACK_EXCHANGE_INVALID = (auto(), "slack", "The Slack installation exchange input is invalid.")
    SLACK_IDENTITY_FAILED = (auto(), "slack", "Slack could not verify the linking identity.")
    SLACK_INSTALLATION_DISABLED = (auto(), "slack", "The Slack workspace installation is disabled.")
    SLACK_INSTALLATION_INVALID = (auto(), "slack", "The Slack workspace installation is invalid.")
    SLACK_INSTALLATION_NOT_FOUND = (auto(), "slack", "This bot has no such workspace installation.")
    SLACK_INSTALL_FAILED = (auto(), "slack", "Slack did not complete the installation.")
    SLACK_INSTALL_UNCONFIGURED = (auto(), "slack", "Slack installation is not configured for this bot.")
    SLACK_LINK_CALLBACK_INVALID = (auto(), "slack", "The Slack link callback failed validation.")
    SLACK_LINK_CONFLICT = (auto(), "slack", "The Slack account link conflicts with another assignment.")
    SLACK_LINK_INVALID = (auto(), "slack", "The Slack account link request is invalid.")
    SLACK_LINK_NOT_FOUND = (auto(), "slack", "The Slack account link was not found.")
    SLACK_LINK_REDIRECT_INVALID = (auto(), "slack", "The Slack linking redirect URI is invalid.")
    SLACK_LINK_UNCONFIGURED = (auto(), "slack", "Slack account linking is not configured.")
    SLACK_PROVISIONING_FAILED = (auto(), "slack", "Slack app provisioning could not complete.")
    SLACK_RECONNECT_REQUIRED = (auto(), "slack", "Reconnect the bot to verify workspace membership.")
    SLACK_REDIRECT_INVALID = (auto(), "slack", "The Slack installation redirect URI is invalid.")
    SLACK_SETTINGS_INVALID = (auto(), "slack", "The Slack application settings are invalid.")
    SLACK_TEST_FAILED = (auto(), "slack", "Slack rejected the installation test.")
    SLACK_VERIFICATION_FAILED = (auto(), "slack", "The Slack request could not be verified.")
    SLACK_WORKSPACE_DENIED = (auto(), "slack", "The bot is unavailable in this workspace.")
    SPREADSHEET_EXPORT_INVALID = (auto(), "artifacts", "The spreadsheet cannot produce this export.")
    SPREADSHEET_REQUIRED = (auto(), "artifacts", "This export requires a spreadsheet artifact.")
    SPREADSHEET_SNAPSHOT_INVALID = (auto(), "artifacts", "No valid calculated snapshot exists.")
    STREAM_CAPACITY_EXHAUSTED = (auto(), "agents", "No streaming slots are available.")
    SUB_AGENT_ID_REQUIRED = (auto(), "catalog", "A sub-agent identifier is required.")
    SUB_AGENT_NOT_FOUND = (auto(), "agents", "The requested sub-agent is missing or unavailable.")
    SUB_AGENT_RELATIONSHIP_INACTIVE = (auto(), "agents", "The sub-agent relationship is inactive.")
    SUB_AGENT_ROUTE_REQUIRED = (auto(), "agents", "Use the sub-agent route for this execution.")
    SUB_AGENT_RUN_FAILED = (auto(), "agents", "Sub-agent execution failed.")
    TASK_CANCEL_CONFLICT = (auto(), "cancellation", "The task cannot accept this cancellation.")
    TASK_CANCEL_DENIED = (auto(), "cancellation", "The caller cannot cancel this background task.")
    TASK_CANCEL_HANDLE_MISSING = (auto(), "cancellation", "The running task lacks a cancellation handle.")
    TASK_CONVERSATION_INVALID = (auto(), "batches", "The task filter has a padded conversation ID.")
    TASK_STATE_CONFLICT = (auto(), "cancellation", "The current task state prevents cancellation.")
    TEAMS_ACTIVITY_INVALID = (auto(), "teams", "The request must contain a Teams activity.")
    TEAMS_APP_ASSIGNED = (auto(), "teams", "Another agent uses this Microsoft app.")
    TEAMS_AUTH_FAILED = (auto(), "teams", "Microsoft activity authentication failed.")
    TEAMS_AUTH_REQUIRED = (auto(), "teams", "Teams requires Microsoft authentication.")
    TEAMS_EMAIL_TAKEN = (auto(), "teams", "Another account uses this email.")
    TEAMS_MESSAGE_INVALID = (auto(), "teams", "The Teams message activity is invalid.")
    TEAMS_TARGET_MISMATCH = (auto(), "teams", "The message targets a different bot or tenant.")
    TEAMS_TENANT_INVALID = (auto(), "teams", "The Teams tenant is invalid.")
    TEAM_BUDGETS_UNSUPPORTED = (auto(), "budget", "Team budgets are unsupported.")
    CHAT_ONLY_MEMBER = (auto(), "auth", "Members of this tenant can only chat; the operation is not part of chatting.")
    TENANT_ADMIN_REQUIRED = (auto(), "auth", "This operation requires a tenant administrator.")
    TENANT_CONFIRMATION_MISMATCH = (auto(), "tenants", "Confirmation must match the tenant path.")
    TENANT_DATABASE_NOT_FOUND = (auto(), "tenants", "The tenant database was not found.")
    TENANT_DELETION_CONFLICT = (auto(), "tenants", "Tenant state prevents deprovisioning.")
    TENANT_DELETION_INVALID = (auto(), "tenants", "The deprovisioning request is invalid.")
    TENANT_OPERATION_NOT_FOUND = (auto(), "tenants", "No such provisioning operation exists.")
    TENANT_PROVISIONING_CONFLICT = (auto(), "tenants", "Provisioning conflicts with current tenant state.")
    TENANT_PROVISIONING_FAILED = (auto(), "tenants", "Tenant provisioning failed.")
    TENANT_PROVISIONING_INVALID = (auto(), "tenants", "The tenant provisioning request is invalid.")
    TENANT_STATUS_UNAVAILABLE = (auto(), "tenants", "Provisioning status is temporarily unavailable.")
    TERMINAL_RUN_MISSING = (auto(), "cancellation", "The owned terminal run source is missing.")
    TOOLKITS_DISABLED = (auto(), "catalog", "Customer toolkits are disabled here.")
    TOOLKIT_IMPORT_INVALID = (auto(), "catalog", "The toolkit cannot be imported as submitted.")
    TOOLKIT_NOT_FOUND = (auto(), "catalog", "The requested toolkit was not found.")
    TOOLKIT_VALIDATION_FAILED = (auto(), "catalog", "The toolkit failed validation.")
    TOOL_ACCESS_DENIED = (auto(), "catalog", "The caller lacks tool configuration permissions.")
    TOOL_AUTHORITY_CHANGED = (auto(), "agents", "Tool execution authority changed.")
    TOOL_CHOICE_EMPTY = (auto(), "tools", "No enabled tool is available for tool choice.")
    TOOL_CHOICE_EXCLUDED = (auto(), "tools", "The chosen tool is excluded by the selection.")
    TOOL_CHOICE_INVALID = (auto(), "tools", "The tool choice function is malformed.")
    TOOL_CHOICE_UNKNOWN = (auto(), "tools", "The chosen tool is unknown.")
    TOOL_REFERENCE_UNKNOWN = (auto(), "tools", "A tool reference could not be resolved.")
    TOOL_RUNTIME_DISABLED = (auto(), "agents", "Runtime policy disables this tool.")
    TOOL_RUNTIME_POLICY_INVALID = (auto(), "agents", "The tool cannot run under this runtime policy.")
    TOOL_SELECTION_INVALID = (auto(), "tools", "The selected tools cannot be resolved.")
    TOPIC_CONFLICT = (auto(), "conversations", "The topic change conflicts with current state.")
    TOPIC_DATE_RANGE_INVALID = (auto(), "conversations", "Topic reports require a range of 1 to 366 days.")
    TOPIC_NAME_TAKEN = (auto(), "conversations", "Another topic already uses this name.")
    TOPIC_SETTINGS_CONFLICT = (auto(), "conversations", "Topic settings conflict with current state.")
    USAGE_COMPARISON_FAILED = (auto(), "usage", "Usage comparisons could not be loaded.")
    USAGE_CURSOR_INVALID = (auto(), "usage", "The usage events cursor does not match this query.")
    USAGE_LATENCY_FAILED = (auto(), "usage", "Latency stages could not be loaded.")
    USAGE_METRICS_FAILED = (auto(), "usage", "Usage metrics could not be loaded.")
    USAGE_SUMMARY_REFRESHING = (auto(), "usage", "Historical cost summaries are refreshing.")
    USAGE_TIMEOUT = (auto(), "usage", "The usage query exceeded its deadline.")
    USAGE_WINDOW_MISMATCH = (auto(), "usage", "The usage window does not match the range.")
    USER_BUDGETS_UNAVAILABLE = (auto(), "budget", "User budgets are unavailable.")
    USER_BUDGETS_UNSUPPORTED = (auto(), "budget", "User budgets are unsupported.")
    USER_OR_MACHINE_SCOPE_REQUIRED = (auto(), "auth", "Supply a user token or a scoped machine token.")
    VARIANTS_REQUIRE_STREAMING = (auto(), "agents", "Response variants require streaming.")


# Framework handlers for request validation, unknown routes and unexpected errors use these status defaults.
# ERR-1/generic-code requires specific codes at application raise sites.
TRANSITIONAL_GENERIC_CODES: frozenset[ErrorCode] = frozenset(
    {
        ErrorCode.AUTHENTICATION_REQUIRED,
        ErrorCode.BAD_REQUEST,
        ErrorCode.CONFLICT,
        ErrorCode.GONE,
        ErrorCode.NOT_FOUND,
        ErrorCode.PERMISSION_DENIED,
        ErrorCode.RATE_LIMITED,
        ErrorCode.REQUEST_INVALID,
        ErrorCode.SERVER_ERROR,
        ErrorCode.SERVICE_UNAVAILABLE,
        ErrorCode.UNSUPPORTED_MEDIA_TYPE,
    }
)


@dataclass(frozen=True)
class ErrorCodeEntry:
    """One registry row, as published in OpenAPI ``x-error-codes``."""

    code: str
    owner: str
    description: str
    transitional: bool = False


def registered_error_codes() -> tuple[ErrorCodeEntry, ...]:
    """Every core and extension code, sorted by code."""
    entries = [
        ErrorCodeEntry(code.value, code.owner, code.description, code in TRANSITIONAL_GENERIC_CODES)
        for code in ErrorCode
    ]
    entries.extend(ErrorCodeEntry(str(code), code.owner, code.description) for code in registered_extension_codes())
    return tuple(sorted(entries, key=lambda entry: entry.code))


def is_registered_error_code(code: object) -> bool:
    """Whether ``code`` is a core ``ErrorCode`` member or a code an extension defined."""
    return isinstance(code, ErrorCode) or is_registered_extension_code(code)

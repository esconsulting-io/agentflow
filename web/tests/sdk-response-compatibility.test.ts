import assert from "node:assert/strict";
import { test } from "node:test";
import type { AgentSummary, AgentDetail } from "../../packages/sdk-ts/src/generated/types.gen.ts";
import type * as Core from "@es-agentflow/sdk";
import { minimalCoreResponses as core, searchWithUnknownTiming } from "./fixtures/sdk-response-contracts.ts";
import { AGENT_SUMMARY_KEYS, AGENT_DETAIL_KEYS, parseMemoryPolicySettings } from "../src/lib/responses/agents.ts";
import { parseConversationMetadata, parseConversationCreationScope, parseConversationFeedbackSummary } from "../src/lib/responses/conversations.ts";
import { parseToolIntegrationAvailability, parseToolIntegrationDependencyAvailability } from "../src/lib/responses/integrations.ts";
import { parseKnowledgeBaseSummary, parseKnowledgeBaseContentPage, parseKnowledgeBaseFile, parseKnowledgeBaseDocumentViewerLocator, parseKBSearchResponse } from "../src/lib/responses/knowledge-bases.ts";
import { parseMcpCatalogEntry, parseMcpServer, parseMcpDiscovery, parseMcpCredentialSummary } from "../src/lib/responses/mcp.ts";
import { parseModelInfo } from "../src/lib/responses/models.ts";
import { mcpStoredScope } from "../src/lib/mcp-discovery.ts";
import { parsePromptChip } from "../src/lib/responses/prompts.ts";
import { parseSkillDraft } from "../src/lib/responses/skills.ts";
import { parseConversationTopicOverview } from "../src/lib/responses/topics.ts";
import { parseUsageBudget, parsePrincipalDisplay, parseBudgetUsageSummary, parseTenantBudget, parseUsageEnforcementReconciliation } from "../src/lib/responses/usage.ts";
import { parseScopedConfigOverride, parseScopedResourceBinding, parseScopeProviderList, parseScopeOptionList } from "../src/lib/responses/resources/admin_scopes.ts";

type NoUnhandledSdkFields<T extends never> = T;
export type AgentSummaryFieldsCovered = NoUnhandledSdkFields<Exclude<keyof AgentSummary, typeof AGENT_SUMMARY_KEYS[number]>>;
export type AgentDetailFieldsCovered = NoUnhandledSdkFields<Exclude<keyof AgentDetail, typeof AGENT_DETAIL_KEYS[number]>>;
export type McpCredentialStatesCovered = NoUnhandledSdkFields<Exclude<Core.McpCredentialSummary["status"], ReturnType<typeof parseMcpCredentialSummary>["status"]>>;

test("agents with omitted memory controls use Core defaults without rejecting their details", () => {
  assert.deepEqual(parseMemoryPolicySettings(core.memoryPolicy), {
    archival_auto_recall: false, conversation_auto_recall: false, min_score: 0.25,
    archival_limit: 10, conversation_limit: 1, conversation_max_chars: 3000,
    include_user_core: true, include_agent_core: true,
  });
  assert.throws(() => parseMemoryPolicySettings({ archival_auto_recall: "false" }), /must be a boolean/);
});

test("conversations without optional attribution or run metadata remain readable as unknown", () => {
  const conversation = parseConversationMetadata(core.conversation);
  assert.deepEqual(conversation.creation_scope, { status: "unknown" });
  assert.equal(conversation.latest_run_status, null);
  const scope = parseConversationCreationScope({ status: "recorded", path: [{ provider: "standalone", scope_type: "product", scope_id: "product" }] } satisfies Core.RecordedConversationCreationScope);
  assert.equal(scope.status === "recorded" && scope.path[0]?.display_name, null);
  assert.deepEqual(parseConversationFeedbackSummary({}), { positive: false, negative: false });
  assert.throws(() => parseConversationCreationScope({ status: "recorded", version: 1, path: [] }), /non-empty path/);
});

test("tool lists accept minimal integration availability while preserving unavailable states", () => {
  assert.deepEqual(parseToolIntegrationAvailability(core.integrationAvailability), { ...core.integrationAvailability, missing_required_provider_ids: [], dependencies: [] });
  const dependency = parseToolIntegrationDependencyAvailability(core.integrationDependency);
  assert.equal(dependency.available, false);
  assert.equal(dependency.capability, null);
  assert.deepEqual(dependency.missing_fields, []);
  assert.deepEqual(dependency.fields, []);
  assert.equal(dependency.reason, null);
  assert.throws(() => parseToolIntegrationAvailability({ ...core.integrationAvailability, dependencies: null }), /must be an array/);
});

test("knowledge-base lists, content and files accept optional description and document defaults", () => {
  assert.equal(parseKnowledgeBaseSummary(core.knowledgeBase).description, null);
  assert.equal(parseKnowledgeBaseContentPage(core.contentPage).page, 1);
  assert.equal(parseKnowledgeBaseDocumentViewerLocator(core.documentLocator)?.source, "knowledge_base");
  const file = parseKnowledgeBaseFile(core.document);
  assert.equal(file.chunk_count, 0);
  assert.equal(file.processing_status, "processed");
  assert.equal(parseKBSearchResponse(searchWithUnknownTiming).search_metadata.kb_timings?.[0]?.duration_ms, null);
  assert.throws(() => parseKnowledgeBaseFile({ ...core.document, chunk_count: "0" }), /must be an integer/);
});

test("MCP servers and catalog entries derive credential ownership from their authentication method", () => {
  for (const auth_type of ["none", "static_headers", "oauth"] as const) {
    const server = parseMcpServer({ ...core.mcpServer, auth_type });
    const catalog = parseMcpCatalogEntry({ ...core.mcpCatalog, auth_type });
    const scope = auth_type === "none" ? null : auth_type === "oauth" ? "user" : "tenant";
    assert.equal(server.default_credential_scope, scope);
    assert.equal(catalog.default_credential_scope, scope);
    assert.deepEqual(server.allowed_credential_scopes, scope === null ? [] : [scope]);
    assert.equal(mcpStoredScope(server), scope);
  }
  assert.equal(parseMcpDiscovery(core.mcpDiscovery).server_name, null);
  const pending = parseMcpCredentialSummary({ credential_scope: "user", user_id: "fixture-user", auth_type: "oauth", status: "pending_projection", background_safe: false, refreshable: false });
  assert.equal(pending.status, "pending_projection");
  assert.throws(() => parseMcpCredentialSummary({ ...pending, status: "unexpected" }), /must be one of/);
});

test("model catalogs keep unknown context and tool capabilities nullable", () => {
  const model = parseModelInfo(core.model);
  assert.equal(model.capabilities.context_window, null);
  assert.equal(model.capabilities.supports_tools, null);
  assert.throws(() => parseModelInfo({ ...core.model, capabilities: { ...core.model.capabilities, contextWindow: "unknown" } }), /must be a non-negative integer/);
});

test("saved starting prompts accept Core crew icons and custom icon identifiers", () => {
  for (const icon of ["crew-lead", "crew-think", "crew-know", "crew-act", "crew-protect", "crew-measure", "crew-under-the-hood", core.promptChip.icon]) {
    assert.equal(parsePromptChip({ ...core.promptChip, icon }).icon, icon);
  }
  assert.throws(() => parsePromptChip({ ...core.promptChip, icon: "unexpected" }), /icon/);
});

test("minimal skill drafts and topic settings use their published defaults", () => {
  const skill = parseSkillDraft(core.skillDraft);
  assert.equal(skill.body, "");
  assert.deepEqual(skill.files, {});
  assert.deepEqual(skill.tags, []);
  const topics = parseConversationTopicOverview(core.topics);
  assert.deepEqual(topics.settings, { enabled: false, allow_creation: true, max_topics: 30 });
});

test("usage and budget screens accept omitted descriptive metadata and documented defaults", () => {
  const budget = parseUsageBudget(core.usageBudget);
  assert.equal(budget.recorded_monthly_cost_usd, 0);
  assert.equal(budget.recorded_monthly_cost_usd_exact, "0");
  assert.deepEqual(parsePrincipalDisplay(core.principal), { ...core.principal, display_name: null, source: null, observed_at: null, profile_status: "unknown" });
  assert.equal(parseBudgetUsageSummary(core.budgetUsage).reporting_only, true);
  assert.equal(parseTenantBudget(core.tenantBudget).admission_strategy, "maximum_billable_attempt");
  assert.equal(parseUsageEnforcementReconciliation(core.reconciliation).user_scope, "tenant_month");
  assert.throws(() => parsePrincipalDisplay({ ...core.principal, kind: "admin" }), /must be one of/);
});

test("scope receipts without optional row metadata still validate identities and versions", () => {
  const override = parseScopedConfigOverride(core.scopedOverride);
  assert.equal(override.id, null);
  assert.equal(override.lock_version, 1);
  const binding = parseScopedResourceBinding(core.scopeBinding);
  assert.equal(binding.id, null);
  assert.equal(binding.resource_id, core.scopeBinding.resource_id);
  assert.throws(() => parseScopedConfigOverride({ ...core.scopedOverride, lock_version: "1" }), /must be an integer/);
});

test("workspace directory providers and scope options load without optional presentation metadata", () => {
  const providers = parseScopeProviderList({ providers: [{ id: "standalone", provider_id: "standalone", label: "Standalone", display_name: "Standalone", levels: [{ id: "product", label: "Product" }] }] } satisfies Core.ScopeProviderListResponse);
  assert.equal(providers.providers[0]?.description, null);
  assert.equal(providers.providers[0]?.levels[0]?.required, true);
  assert.deepEqual(providers.providers[0]?.levels[0]?.metadata, {});
  const options = parseScopeOptionList({ items: [{ id: "product", label: "Product", value: "product", level_id: "product", display_name: "Product", ref: { provider: "standalone", scope_type: "product", scope_id: "product" } }], options: [] } satisfies Core.ScopeOptionListResponse);
  assert.equal(options.items[0]?.disabled, false);
  assert.equal(options.items[0]?.parent_ref, null);
});

test("workspace discovery keeps each Core level permission as sent and rejects malformed flags", () => {
  for (const key of ["can_enter", "can_grant", "can_create"] as const) {
    const parse = (value: unknown) => parseScopeProviderList({ providers: [{
      id: "standalone", provider_id: "standalone", label: "Standalone", display_name: "Standalone",
      levels: [{ id: "product", label: "Product", [key]: value }],
    }] }).providers[0]!.levels[0]![key];
    for (const value of [null, true, false]) assert.equal(parse(value), value);
    assert.throws(() => parse("false"), new TypeError(`${key} must be a boolean or null`));
  }
});

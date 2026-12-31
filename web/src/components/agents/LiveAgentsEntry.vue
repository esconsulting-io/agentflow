<script setup lang="ts">
import { provideBrandFonts } from "../../lib/brand-fonts";
import { holdStartupWhile } from "../../composables/startup-readiness";
import { useLazyComponents } from "../../composables/lazy-component";
import { createSdkExperimentsRepository } from "../../lib/sdk-experiments-repository";
import type { ExperimentsRepository } from "../../lib/experiments";
import {createSdkKbIndexRepository} from '../../lib/sdk-kb-index-recovery';
import type {KbIndexRepository} from '../../lib/kb-index-recovery';
import {createSdkKbConfigurationRepository} from '../../lib/sdk-kb-configuration';
import type {KbConfigurationRepository} from '../../lib/kb-configuration';
import {createSdkKbReplacementRepository} from '../../lib/sdk-kb-replacement';
import type {KbReplacementRepository} from '../../lib/kb-replacement';
import {createSdkKbAvailabilityRepository,retireSdkKbAvailabilitySession} from '../../lib/sdk-kb-availability';
import type {KbAvailabilityRepository} from '../../lib/kb-availability';
import {createSdkKbRecoveryRepository,retireSdkKbRecoverySession} from '../../lib/sdk-kb-recovery';
import type {KbRecoveryRepository} from '../../lib/kb-recovery';
import { AcornHeading, AcornText } from "../AcornTypography";
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, toRaw, useId } from "vue";
import { AcornBox, AcornButton, AcornForm, AcornFormField, AcornInlineAlert, AcornSelect, AcornStack, AcornSurfaceHeader } from "@es-agentflow/acorn-ui-vue";
import type { SelectChangeRequestDetail, SelectElement } from "@es-agentflow/acorn-ui-vue";
import type { AuthenticatedWorkspace } from "../../lib/types";
import type { AgentsRepository } from "../../lib/agents";
import { agentsContextKey, agentsPath } from "../../lib/agents";
import { chatPath } from "../../lib/chat-replay";
import { scopesPath, legacyHierarchy, legacyCopy } from "../../lib/standalone-access";
import { contextUrl, createSdkScopeDirectory, loadConfiguredScopeProvider } from "../../lib/workspace-scope";
import type { WorkspaceContext } from "../../lib/workspace-scope";
import { createSdkAgentsRepository } from "../../lib/sdk-agents-repository";
import { canManageAgents, hiddenSections, withAccess } from "../../lib/agents/access";
import { accessDenied } from "../../lib/agents/aggregate-save";
import { workspaceAccessDenied, workspaceRefused } from "../../lib/workspace-scope";
import { hostedTenantContext, hostedTenantDirectory, openTokenTenant, tenantAdminRequired } from "../../lib/hosted-tenant";
import type { ScopeProvider } from "../../lib/responses/resources/admin_scopes.ts";
import { isLocalSession } from "../../lib/local-session";
import { localContext, localDirectory } from "../../lib/local-workspace";
import { createSdkKnowledgeBasesRepository } from "../../lib/sdk-knowledge-bases-repository";
import type { KnowledgeBasesRepository } from "../../lib/knowledge-bases";
import { createSdkModelAccessRepository } from "../../lib/sdk-model-access-repository";
import type { ModelAccessRepository } from "../../lib/model-access-repository";
import { modelAccessPath } from "../../lib/model-access";
import { createSdkTenantAccess } from "../../lib/sdk-tenant-access";
import type { AuthorizedTenant } from "../../lib/sdk-tenant-access";
import { createChildScopeReportRead } from "../../lib/child-scope-reports";
import { createSdkCostRepository, retireSdkCostSession } from "../../lib/sdk-cost-repository";
import type { CostRepository } from "../../lib/cost";
import {createSdkUsageRepository,retireSdkUsageSession} from "../../lib/sdk-usage-repository";
import type {UsageRepository} from "../../lib/usage";
import {createSdkAdminExplorer} from "../../lib/sdk-admin-explorer";
import {parseExplorerRoute} from "../../lib/admin-explorer-route";
import type {ExplorerRepository} from "../../lib/admin-explorer";
import { createSdkToolsRepository, retireSdkToolsSession } from "../../lib/sdk-tools-repository";
import type { ToolsRepository } from "../../lib/tools-repository";
import { createSdkArtifactsRepository, retireSdkArtifactsSession } from "../../lib/sdk-artifacts-repository";
import type { ArtifactsRepository } from "../../lib/artifacts-repository";
import { createSdkMentionsRepository, retireSdkMentionsSession } from "../../lib/sdk-mentions-repository";
import { createSdkGuardrailsRepository, retireSdkGuardrailsSession } from "../../lib/sdk-guardrails-repository";
import { createSdkSkillsRepository, retireSdkSkillsSession } from "../../lib/sdk-skills-repository";
import type { SdkSkillsRepository } from "../../lib/sdk-skills-repository";
import type { GuardrailsRepository } from "../../lib/guardrails";
import type { SdkMentionsRepository } from "../../lib/sdk-mentions-repository";
import {createSdkPersonalRepository,retireSdkPersonalSession} from '../../lib/sdk-personal-context';
import type {PersonalRepository} from '../../lib/personal-context';
import {createSdkMemoryCapabilityRepository,retireSdkMemoryCapabilitySession} from '../../lib/sdk-memory-capability';
import type {MemoryCapabilityRepository} from '../../lib/memory-capability';
import {createSdkMemoryCatalogRepository,retireSdkMemoryCatalogSession} from '../../lib/sdk-memory-catalog';
import type {MemoryCatalogRepository} from '../../lib/memory-catalog';
import {createSdkWikiRepository,retireSdkWikiSession} from '../../lib/sdk-wiki-repository';
import type {WikiRepository} from '../../lib/wiki';
import {createSdkBrandProfileRepository} from '../../lib/sdk-brand-profile';
import type {BrandProfileRepository} from '../../lib/brand-profile';
import {createSdkBrandAssetsRepository,retireSdkBrandSession} from '../../lib/sdk-brand-assets';
import type {BrandAssetsRepository} from '../../lib/brand-assets';
import {createSdkFilesRepository,retireSdkFilesSession} from '../../lib/sdk-workspace-files';
import type {WorkspaceFilesRepository} from '../../lib/workspace-files';
import { chatAgentIcons } from '../../lib/chat-agent-icons';
import {createSdkChatRepository,retireSdkChatSession} from '../../lib/sdk-chat-repository';
import type {ChatRepository} from '../../lib/live-chat';
import { routedViews } from "../../lib/routed-views";
import { isTaggingModelRoute, topicsPath } from "../../lib/conversation-topics";
import { createSdkTopicsRepository } from "../../lib/sdk-conversation-topics";
import { createSdkTopicAnalyticsRepository } from "../../lib/sdk-topic-analytics";
import type { ChatConfigurationRepository } from "../../lib/chat-configuration";
import { chatConfigurationPath } from "../../lib/workspace-navigation";
import { createSdkChatConfigurationRepository } from "../../lib/sdk-chat-configuration-repository";
import { isTenantAdminScope } from "../../lib/agents/grant.ts";
import { createSdkEvaluationsRepository } from "../../lib/evaluations/sdk-repository";
import type { EvaluationsRepository } from "../../lib/evaluations/contracts";
import { createSessionAuthorityCache } from "../../lib/session-authority-cache";
import AgentsWorkspace from "./AgentsWorkspace.vue";
import ScopePickerForm from "./ScopePickerForm.vue";

const { lazy } = useLazyComponents();
const ScopeManagementPage = lazy(() => import("../scopes/ScopeManagementPage.vue"));
const MemberWorkspace = lazy(() => import("../chat/MemberWorkspace.vue"));

// A Boolean prop that is not passed would be false, so the default is stated: the section is on unless it is turned off.
const props = withDefaults(defineProps<{ workspace: AuthenticatedWorkspace; verifiedTenant?: AuthorizedTenant; /** False when the deployment turns the Knowledge Bases section off (P16). */ knowledgeBases?: boolean }>(), { knowledgeBases: true });
const emit = defineEmits<{ signOut: []; changeTenant: [] }>();
// The deployed host owns member/admin routing. Explicit standalone mode also
// supports administrative clients that do not use that tenant-switching host.
const standalone = props.workspace.tenantMode === 'standalone' && !props.workspace.tenantAccess;
const hostedFixed = props.workspace.tenantMode === "fixed";
const localDevelopment = isLocalSession(props.workspace.agentflow);
const singleTenant = props.workspace.tenantMode === "single" || hostedFixed;
const tokenTenant = props.workspace.tenantMode === "token" && !props.workspace.tenantAccess;
const id = useId();
const tenantAccess = standalone ? createSdkTenantAccess({ client: props.workspace.agentflow }) : null;
const tenant = shallowRef<AuthorizedTenant | null>(null), tenants = ref<AuthorizedTenant[]>([]), tenantChoice = ref('');
let authorityCache = createSessionAuthorityCache();
const client = shallowRef(props.workspace.agentflow), directory = shallowRef(hostedFixed ? hostedTenantDirectory(client.value)! : singleTenant ? localDirectory : createSdkScopeDirectory(client.value, authorityCache.seedFetch(fetch), { cache: true }));
provideBrandFonts(() => client.value);
const analyticsRepository = computed(() => createSdkTopicAnalyticsRepository({
  client: client.value, tenant: tenant.value ?? props.verifiedTenant, claimNamespace: props.workspace.claimNamespace,
}));
const activeTenant = computed(() => tenant.value ?? props.verifiedTenant);
const verifiedRole = computed(() => activeTenant.value?.role ?? props.workspace.tenantRole);
const tenantAdmin = computed(() => localDevelopment || (verifiedRole.value ? verifiedRole.value === "admin" :
  props.workspace.scopes !== null && isTenantAdminScope(props.workspace.scopes)));
const topicsRepository = computed(() => tenantAdmin.value ? createSdkTopicsRepository(client.value, activeTenant.value) : undefined);
const experimentsRepository = shallowRef<ExperimentsRepository | null>(null);
const operationSession = props.workspace.operationSession ?? props.workspace.agentflow;
const childScopeReportRead = computed(() => {
  const activeClient = client.value;
  const options = { client: activeClient, session: operationSession, authorityCache };
  return createChildScopeReportRead({
    cost: context => createSdkCostRepository({ ...options, context }),
    usage: context => createSdkUsageRepository({ ...options, context }),
  });
});
const repository = shallowRef<AgentsRepository | null>(null), active = shallowRef<WorkspaceContext | null>(null);
const kbRecoveryRepository=shallowRef<KbRecoveryRepository|null>(null);
const kbAvailabilityRepository=shallowRef<KbAvailabilityRepository|null>(null);
const kbIndexRepository=shallowRef<KbIndexRepository|null>(null);
const kbConfigurationRepository=shallowRef<KbConfigurationRepository|null>(null);
const kbReplacementRepository=shallowRef<KbReplacementRepository|null>(null);
const knowledgeBasesRepository = shallowRef<KnowledgeBasesRepository | null>(null), costRepository = shallowRef<CostRepository | null>(null), toolsRepository = shallowRef<ToolsRepository | null>(null);
const explorerRepository = shallowRef<ExplorerRepository | null>(null);
const usageRepository = shallowRef<UsageRepository | null>(null);
const artifactsRepository = shallowRef<ArtifactsRepository | null>(null);
const mentionsRepository = shallowRef<SdkMentionsRepository | null>(null);
const chatConfiguration = shallowRef<ChatConfigurationRepository | null>(null);
const chatRepository=shallowRef<ChatRepository|null>(null);
const evaluationsRepository = shallowRef<EvaluationsRepository | null>(null);
const guardrailsRepository = shallowRef<GuardrailsRepository | null>(null);
const personalRepository=shallowRef<PersonalRepository|null>(null);
const memoryCapabilityRepository=shallowRef<MemoryCapabilityRepository|null>(null);
const memoryCatalogRepository=shallowRef<MemoryCatalogRepository|null>(null);
const wikiRepository=shallowRef<WikiRepository|null>(null);
const brandProfileRepository=shallowRef<BrandProfileRepository|null>(null);
const brandAssetsRepository=shallowRef<BrandAssetsRepository|null>(null);
const filesRepository=shallowRef<WorkspaceFilesRepository|null>(null);
const skillsRepository = shallowRef<SdkSkillsRepository | null>(null);
const modelAccessRepository = shallowRef<ModelAccessRepository | null>(standalone ? null : createSdkModelAccessRepository({ client: client.value, tenantId: props.workspace.tenantAccess ? props.workspace.tenantLabel : undefined, authorityCache }));
const loading = ref(true), error = ref<string | null>(null), heading = ref<HTMLElement | null>(null);
/** The directory refused the caller (403). Trying again cannot succeed, so Retry is not offered (Fix A). */
const denied = ref(false);
/** The directory itself answered and only the linked workspace refused: the user can still choose another one (review F5). */
const canChoose = ref(false);
const member = ref(false);
const managingScopes = ref(false);
const scopeManagement = ref(false);
const legacy = ref(false);
let agentsLocation: string = agentsPath;
let request: AbortController | null = null;
function commit(selection: WorkspaceContext) {
  const context: WorkspaceContext = { ...selection, provider: toRaw(selection.provider), path: toRaw(selection.path) };
  // P16: the workspace's access is decided once, here, and reaches every scene through the catalog read.
  // A tenant chosen here in standalone mode carries the role Core listed for it; an admin there manages agents whatever the sign-in token says.
  const access = { manage: canManageAgents(props.workspace.scopes) || verifiedRole.value === "admin", knowledgeBases: props.knowledgeBases };
  const next = withAccess(createSdkAgentsRepository({ client: client.value, providerId: context.provider.provider_id, scope: context.path, tenantAvailability: context.singleTenant === true, includeUnavailable:access.manage,withoutSections: hiddenSections(access), fetch: authorityCache.seedFetch(fetch) }), access);
  kbIndexRepository.value?.detach();kbIndexRepository.value=createSdkKbIndexRepository({client:client.value,session:operationSession,providerId:context.provider.provider_id,scope:context.path});
  kbConfigurationRepository.value?.detach();kbConfigurationRepository.value=createSdkKbConfigurationRepository({client:client.value,session:operationSession,providerId:context.provider.provider_id,scope:context.path});
  kbReplacementRepository.value?.detach();kbReplacementRepository.value=createSdkKbReplacementRepository({client:client.value,session:operationSession,providerId:context.provider.provider_id,scope:context.path});
  kbAvailabilityRepository.value?.detach();kbAvailabilityRepository.value=createSdkKbAvailabilityRepository({client:client.value,session:operationSession,providerId:context.provider.provider_id,scope:context.path,fetch:authorityCache.seedFetch(fetch)});
  kbRecoveryRepository.value?.detach();kbRecoveryRepository.value=createSdkKbRecoveryRepository({client:client.value,session:operationSession,providerId:context.provider.provider_id,scope:context.path});
  knowledgeBasesRepository.value = createSdkKnowledgeBasesRepository({ client: client.value, providerId: context.provider.provider_id, scope: context.path });
  costRepository.value?.retire?.();
  costRepository.value = createSdkCostRepository({ client: client.value, session: operationSession, context, authorityCache });
  explorerRepository.value?.retire?.();
  explorerRepository.value = createSdkAdminExplorer({
    client: client.value, scope: context.path,
    verifiedTenantAdmin: props.verifiedTenant?.role === "admin" || tenant.value?.role === "admin",
  });
  usageRepository.value?.retire?.();
  usageRepository.value = createSdkUsageRepository({client:client.value,session:operationSession,context,authorityCache});
  toolsRepository.value?.retire?.();
  toolsRepository.value = createSdkToolsRepository({ client: client.value, session: operationSession, context, authorityCache });
  artifactsRepository.value?.retire?.();
  artifactsRepository.value = createSdkArtifactsRepository({ client: client.value, session: operationSession, context, authorityCache });
  brandProfileRepository.value?.retire();brandProfileRepository.value=createSdkBrandProfileRepository({client:client.value,session:operationSession});
  brandAssetsRepository.value?.retire();brandAssetsRepository.value=createSdkBrandAssetsRepository({client:client.value,session:operationSession});
  memoryCatalogRepository.value?.retire();memoryCatalogRepository.value=createSdkMemoryCatalogRepository({client:client.value,session:operationSession,context});
  memoryCapabilityRepository.value?.retire();memoryCapabilityRepository.value=createSdkMemoryCapabilityRepository({client:client.value,session:operationSession});
  personalRepository.value?.retire();personalRepository.value=createSdkPersonalRepository({client:client.value,session:operationSession});
  wikiRepository.value?.retire();wikiRepository.value=createSdkWikiRepository({client:client.value,session:operationSession,context});
  filesRepository.value?.retire();filesRepository.value=createSdkFilesRepository({client:client.value,session:operationSession,context});
  skillsRepository.value?.retire?.();
  skillsRepository.value = createSdkSkillsRepository({ client: client.value, session: operationSession, context, authorityCache });
  guardrailsRepository.value?.retire?.();
  guardrailsRepository.value = createSdkGuardrailsRepository({ client: client.value, session: operationSession, context, authorityCache });
  mentionsRepository.value?.retire();
  mentionsRepository.value = createSdkMentionsRepository({ client: client.value, session: operationSession, context, authorityCache });
  chatRepository.value?.retire();
  chatConfiguration.value?.retire?.();
  chatConfiguration.value = createSdkChatConfigurationRepository({ client: client.value, session: operationSession, context, fetch: authorityCache.seedFetch(fetch) });
  chatRepository.value=createSdkChatRepository({
    resolveAgentIcon: chatAgentIcons(next.tenantIcons),
    client:client.value,session:operationSession,context,
    localDevelopment,
    verifiedTenantRole:verifiedRole.value,canTestInAgentLab:tenantAdmin.value,authorityCache,
  });
  experimentsRepository.value?.retire?.();
  const expectedTenant = tenant.value?.tenant ?? props.workspace.tenantLabel;
  experimentsRepository.value = createSdkExperimentsRepository(
    client.value, context.path !== null, expectedTenant, undefined, tenantAdmin.value,
  );
  evaluationsRepository.value?.retire();
  evaluationsRepository.value = createSdkEvaluationsRepository({
    client: client.value, admin: tenantAdmin.value, expectedTenant,
  });
  if (!context.singleTenant) window.history.replaceState(window.history.state, "", contextUrl(new URL(window.location.href), context));
  active.value = context;
  repository.value = context.singleTenant ? { ...next, contextKey: agentsContextKey("") } : next;
}
function selectTenant(value: string) {
  authorityCache.retire();
  authorityCache = createSessionAuthorityCache();
  costRepository.value?.retire?.();costRepository.value=null;
  usageRepository.value?.retire?.();usageRepository.value=null;
  toolsRepository.value?.retire?.();toolsRepository.value=null;
  artifactsRepository.value?.retire?.();artifactsRepository.value=null;
  modelAccessRepository.value?.retire?.();modelAccessRepository.value=null;
  brandProfileRepository.value?.retire();brandProfileRepository.value=null;
  brandAssetsRepository.value?.retire();brandAssetsRepository.value=null;
  memoryCapabilityRepository.value?.retire();memoryCapabilityRepository.value=null;
  personalRepository.value?.retire();personalRepository.value=null;
  const verified = tenantAccess!.select(value); tenant.value = verified.tenant; client.value = verified.client;
  directory.value = createSdkScopeDirectory(verified.client, authorityCache.seedFetch(fetch), { cache: true });
  modelAccessRepository.value = createSdkModelAccessRepository({ client: verified.client, tenantId: verified.tenant.tenant, authorityCache });
}
function openFlat(context: WorkspaceContext) {
  const url = new URL(window.location.href);
  for (const key of ["tenant", "provider", "scopeType", "scopeId"]) url.searchParams.delete(key);
  if (url.pathname === scopesPath) url.pathname = agentsPath;
  window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash);
  managingScopes.value = false;
  commit(context);
}
function openMemberChat() {
  const url = new URL(window.location.href);
  if (url.pathname !== "/chat" && url.pathname !== chatPath) Object.assign(url, { pathname: chatPath, search: "", hash: "" });
  for (const key of ["tenant", "provider", "scopeType", "scopeId"]) url.searchParams.delete(key);
  window.history.replaceState(window.history.state, "", url);
  managingScopes.value = false;
  member.value = true;
}
async function openTokenWorkspace(current: AbortController): Promise<boolean> {
  let providers: ScopeProvider[];
  try { providers = await directory.value.providers(current.signal); }
  catch (cause) {
    if (current !== request || current.signal.aborted) return true;
    if (tenantAdminRequired(cause)) {
      if (requestsScopedTarget()) throw new Error("Missing scope.");
      openMemberChat();
      return true;
    }
    throw cause;
  }
  if (current !== request || current.signal.aborted) return true;
  legacy.value = providers.length === 1 && legacyHierarchy(providers[0]);
  if (!providers.length && requestsScopedTarget()) throw new Error("Missing scope.");
  const flat = await openTokenTenant(client.value, providers, current.signal);
  if (current !== request || current.signal.aborted) return true;
  scopeManagement.value = providers.some(provider => provider.levels.length > 0);
  if (flat) { openFlat(flat); return true; }
  if (window.location.pathname !== scopesPath || hasScopeLink()) return false;
  managingScopes.value = scopeManagement.value;
  if (!scopeManagement.value) window.history.replaceState(window.history.state, "", agentsPath);
  return scopeManagement.value;
}
function requestsScopedTarget() {
  const params = new URLSearchParams(window.location.search);
  return hasScopeLink() && (params.get("scopeType") !== "tenant" || params.has("scopeId"));
}
function hasScopeLink() {
  const params = new URLSearchParams(window.location.search);
  return ["provider", "scopeType", "scopeId"].some(key => params.has(key));
}
async function restore() {
  request?.abort(); const current = request = new AbortController(); loading.value = true; error.value = null; denied.value = false; canChoose.value = false;
  const params = new URLSearchParams(window.location.search), requested = params.get("provider");
  // True once the directory has answered and the linked workspace itself is being authorized.
  let resolving = false;
  try {
    if (["tenant", "provider", "scopeType", "scopeId"].some(key => params.getAll(key).length > 1)) throw new Error("Ambiguous workspace.");
    if (singleTenant && requestsScopedTarget()) throw new Error("Missing scope.");
    if (hostedFixed && props.workspace.tenantRole === "member") { openMemberChat(); return; }
    if (singleTenant) {
      openFlat(hostedFixed ? hostedTenantContext(client.value)! : localContext);
      return;
    }
    if (tokenTenant && await openTokenWorkspace(current)) return;
    if (tenantAccess && !tenant.value) {
      const options = await tenantAccess.list(current.signal);
      if (current !== request || current.signal.aborted) return;
      tenants.value = options;
      const requestedTenant = params.get('tenant');
      if (!requestedTenant) return;
      if (!options.some(option => option.tenant === requestedTenant)) { error.value = 'This tenant is not available to your account. Choose an authorized tenant.'; return; }
      selectTenant(requestedTenant);
    }
    if (props.workspace.tenantAccess) {
      const providers = await directory.value.providers(current.signal);
      if (current !== request || current.signal.aborted) return;
      legacy.value = providers.length === 1 && legacyHierarchy(providers[0]);
      scopeManagement.value = providers.some(provider => provider.levels.length > 0);
      if (scopeManagement.value && window.location.pathname === scopesPath && !hasScopeLink()) {
        managingScopes.value = true;
        return;
      }
      if (!providers.length) {
        if (requestsScopedTarget()) throw new Error("Missing scope.");
        managingScopes.value = false;
        commit({ ...localContext, localDevelopment: false });
        return;
      }
    }
    const explorer = parseExplorerRoute(window.location.pathname);
    const configured = hasScopeLink();
    const tenantRole = tenant.value?.role ?? props.verifiedTenant?.role;
    if (explorer && (tenantRole === "member" ||
      tenantRole !== "admin" && props.workspace.scopes !== null && !canManageAgents(props.workspace.scopes))) {
      denied.value = true;
      error.value = "Only tenant administrators can review conversations.";
      return;
    }
    const { pathname, search } = window.location;
    if (!configured && !explorer && pathname !== routedViews.extensionSettings.path && pathname !== topicsPath && !isTaggingModelRoute(pathname, search)) return;
    const type = configured ? params.get("scopeType") : "tenant", scopeId = params.get("scopeId");
    const validTarget = Boolean(type && (type === "tenant" ? !params.has("scopeId") : Boolean(scopeId)));
    let context: WorkspaceContext;
    if (configured && requested && validTarget && directory.value.resolveConfigured) {
      context = await directory.value.resolveConfigured(
        requested,
        type === "tenant" ? null : { provider: requested, scope_type: type!, scope_id: scopeId! },
        current.signal,
        { singleProvider: !standalone, onResolving: () => { resolving = true; } },
      );
    } else {
      const provider = standalone && requested
        ? (await directory.value.providers(current.signal)).find(item => item.provider_id === requested)
        : await loadConfiguredScopeProvider(directory.value, current.signal);
      if (!provider || configured && provider.provider_id !== requested) throw new Error("Unknown provider.");
      if (!validTarget) throw new Error("Incomplete workspace selection.");
      resolving = true;
      context = await directory.value.resolve(provider, type === "tenant" ? null : { provider: provider.provider_id, scope_type: type!, scope_id: scopeId! }, current.signal);
    }
    if (current === request && !current.signal.aborted) {
      if (window.location.pathname === scopesPath && scopeManagement.value) managingScopes.value = true;
      else commit(context);
    }
  } catch (cause) {
    if (current === request && !current.signal.aborted && !error.value) {
      // Fix A: a 403 is not a failure to retry. A refusal by the directory says what access is needed; a refusal by
      // the linked workspace alone leaves the choice of another one open (review F5).
      denied.value = accessDenied(cause);canChoose.value = denied.value && resolving;
      error.value = denied.value ? (resolving ? workspaceRefused : workspaceAccessDenied)
        : !hasScopeLink() ? "Couldn’t load authorized workspaces. Check your session and access, then retry."
        : "This workspace could not be authorized or loaded. Check your access and try again.";
    }
  }
  finally { if (current === request) loading.value = false; }
}
/** The picker's own read of the directory was refused: this page says so once, in place of a form with nothing to choose. */
function refusedByDirectory() { denied.value = true;canChoose.value = false;error.value = workspaceAccessDenied; }
async function openTenant() {
  if (!tenantAccess || !tenantChoice.value || loading.value) return;
  request?.abort(); const current = request = new AbortController(); loading.value = true; error.value = null;
  try {
    const options = await tenantAccess.list(current.signal);
    if (current !== request || current.signal.aborted) return;
    tenants.value = options; selectTenant(tenantChoice.value);
    const url = new URL(window.location.href); url.searchParams.set('tenant', tenant.value!.tenant);
    window.history.replaceState(window.history.state, '', url.pathname + url.search + url.hash);
  } catch { if (current === request && !current.signal.aborted) error.value = 'Couldn’t open this tenant. Check your access and choose an authorized tenant.'; return; }
  finally { if (current === request) loading.value = false; }
  if (current === request) await restore();
}
function chooseTenant(event: CustomEvent<SelectChangeRequestDetail>) { tenantChoice.value = event.detail.value ?? ''; (event.currentTarget as SelectElement).value = tenantChoice.value || null; }
function clearTarget() {
  chatConfiguration.value?.retire?.();chatConfiguration.value=null;
  experimentsRepository.value?.retire?.(); experimentsRepository.value = null;
  chatRepository.value?.retire();chatRepository.value=null;
  explorerRepository.value?.retire?.();explorerRepository.value=null;
  evaluationsRepository.value?.retire();evaluationsRepository.value=null;
  skillsRepository.value?.retire?.(); skillsRepository.value = null;
  guardrailsRepository.value?.retire?.(); guardrailsRepository.value = null;
  memoryCatalogRepository.value?.retire();memoryCatalogRepository.value=null;
  memoryCapabilityRepository.value?.retire();memoryCapabilityRepository.value=null;
  personalRepository.value?.retire();personalRepository.value=null;
  wikiRepository.value?.retire();wikiRepository.value=null;
  filesRepository.value?.retire();filesRepository.value=null;brandAssetsRepository.value?.retire();brandAssetsRepository.value=null;brandProfileRepository.value?.retire();brandProfileRepository.value=null;
  mentionsRepository.value?.retire(); mentionsRepository.value = null;
  kbRecoveryRepository.value?.retire();kbRecoveryRepository.value=null;kbAvailabilityRepository.value?.retire();kbAvailabilityRepository.value=null;kbReplacementRepository.value?.retire();kbReplacementRepository.value=null;kbConfigurationRepository.value?.retire();kbConfigurationRepository.value=null;kbIndexRepository.value?.retire();kbIndexRepository.value=null;
  authorityCache.retire();
  authorityCache = createSessionAuthorityCache();
  costRepository.value?.retire?.();
  usageRepository.value?.retire?.();
  toolsRepository.value?.retire?.();
  artifactsRepository.value?.retire?.();
  modelAccessRepository.value?.retire?.();
  request?.abort(); repository.value = null; knowledgeBasesRepository.value = null; costRepository.value = null; usageRepository.value = null; toolsRepository.value = null; artifactsRepository.value = null; active.value = null;
  if (standalone) {
    modelAccessRepository.value = null; tenant.value = null; tenantChoice.value = '';
    client.value = props.workspace.agentflow; directory.value = createSdkScopeDirectory(client.value, authorityCache.seedFetch(fetch), { cache: true });
  } else {
    directory.value = createSdkScopeDirectory(client.value, authorityCache.seedFetch(fetch), { cache: true });
    modelAccessRepository.value = createSdkModelAccessRepository({ client: client.value, tenantId: props.workspace.tenantAccess ? props.workspace.tenantLabel : undefined, authorityCache });
  }
}
function changeWorkspace() {
  clearTarget(); error.value = null; denied.value = false; canChoose.value = false; loading.value = false;
  const url = new URL(window.location.href); for (const key of ["provider", "scopeType", "scopeId", ...(standalone ? ['tenant'] : [])]) url.searchParams.delete(key);
  window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash);
  if (url.pathname === scopesPath) window.history.replaceState(window.history.state, "", agentsPath);
  if (standalone || singleTenant || tokenTenant) void restore();
  // The button that was pressed is gone with the message: focus goes to the heading of the choice it leads to (review N3).
  void nextTick(() => heading.value?.focus());
}
function leaveWorkspace() { if (props.workspace.tenantAccess) emit('changeTenant'); else changeWorkspace(); }
function changeTenant() { if (props.workspace.tenantAccess) emit('changeTenant'); else { clearTarget(); void restore(); } }
function initialActionLabel() { return window.location.pathname === chatConfigurationPath ? 'Open Chat Configuration' : window.location.pathname === '/configuration/skills' ? 'Open Skills' : window.location.pathname === '/configuration/guardrails' ? 'Open Guardrails' : window.location.pathname === '/configuration/mentions' ? 'Open Mentions' : window.location.pathname === '/configuration/artifacts' ? 'Open Artifacts' : window.location.pathname === '/configuration/usage' ? 'Open Usage' : window.location.pathname === modelAccessPath ? 'Open Model Access' : window.location.pathname === '/configuration/tools' || window.location.pathname === '/chat' ? 'Open Tools' : window.location.pathname === '/context/knowledge-bases' ? 'Open Knowledge Bases' : 'Open agents'; }
function openScopes() { agentsLocation = window.location.pathname + window.location.search + window.location.hash; request?.abort(); window.history.pushState(null, "", scopesPath); managingScopes.value = true; }
function backToAgents() { window.history.pushState(null, "", agentsLocation); updatePage(); }
function updatePage() {
  if (member.value) { openMemberChat(); return; }
  if ((singleTenant || !scopeManagement.value) && window.location.pathname === scopesPath) {
    window.history.replaceState(window.history.state, "", agentsPath);
    managingScopes.value = false;
    void restore();
    return;
  }
  const next = window.location.pathname === scopesPath;
  if (next === managingScopes.value) return;
  managingScopes.value = next;
  if (next) request?.abort(); else { authorityCache.invalidate(); repository.value = null; active.value = null; void restore(); }
}
onMounted(() => { window.addEventListener('popstate', updatePage); void restore(); });
onBeforeUnmount(() => {
  authorityCache.retire();
  costRepository.value?.retire?.();
  usageRepository.value?.retire?.();
  toolsRepository.value?.retire?.();
  artifactsRepository.value?.retire?.();
  modelAccessRepository.value?.retire?.();
  evaluationsRepository.value?.retire();
  chatRepository.value?.retire();
  chatConfiguration.value?.retire?.();
  explorerRepository.value?.retire?.();
  window.removeEventListener('popstate', updatePage); request?.abort();
  skillsRepository.value?.retire?.();
  guardrailsRepository.value?.retire?.();
  kbIndexRepository.value?.retire();kbConfigurationRepository.value?.retire();kbReplacementRepository.value?.retire();kbAvailabilityRepository.value?.retire();kbRecoveryRepository.value?.retire();memoryCatalogRepository.value?.retire();memoryCapabilityRepository.value?.retire();personalRepository.value?.retire();wikiRepository.value?.retire();filesRepository.value?.retire();brandAssetsRepository.value?.retire();brandProfileRepository.value?.retire();
  mentionsRepository.value?.retire();
  if (!props.workspace.operationSession) { retireSdkCostSession(operationSession); retireSdkUsageSession(operationSession); retireSdkToolsSession(operationSession); retireSdkArtifactsSession(operationSession); retireSdkMentionsSession(operationSession); retireSdkGuardrailsSession(operationSession); retireSdkSkillsSession(operationSession); retireSdkMemoryCatalogSession(operationSession);retireSdkMemoryCapabilitySession(operationSession);retireSdkPersonalSession(operationSession); retireSdkWikiSession(operationSession);retireSdkFilesSession(operationSession);retireSdkBrandSession(operationSession);retireSdkKbRecoverySession(operationSession);retireSdkKbAvailabilitySession(operationSession); retireSdkChatSession(operationSession); }
  experimentsRepository.value?.retire?.();
  tenantAccess?.clear();
});
holdStartupWhile(() => loading.value && !managingScopes.value);
</script>

<template>
  <MemberWorkspace v-if="member" :workspace="workspace" @sign-out="emit('signOut')" />
  <ScopeManagementPage v-else-if="managingScopes && workspace.scopeAdmin && !standalone" :admin="workspace.scopeAdmin" :directory="directory" :tenant-label="workspace.tenantLabel" :can-change-tenant="!!workspace.tenantAccess" @back="backToAgents" @change-tenant="emit('changeTenant')" @sign-out="emit('signOut')" />
  <AgentsWorkspace :settings-session="client" v-else-if="repository && active && knowledgeBasesRepository && modelAccessRepository && costRepository && usageRepository && toolsRepository && artifactsRepository && mentionsRepository && guardrailsRepository && skillsRepository" :repository="repository" :evaluations-repository="evaluationsRepository ?? undefined" :experiments-repository="experimentsRepository ?? undefined" :explorer-repository="explorerRepository ?? undefined" :analytics-repository="analyticsRepository" :topics-repository="topicsRepository" :chat-repository="chatRepository??undefined" :chat-configuration-repository="chatConfiguration??undefined" :knowledge-bases-repository="knowledgeBasesRepository" :kb-recovery-repository="kbRecoveryRepository??undefined" :kb-availability-repository="kbAvailabilityRepository??undefined" :kb-replacement-repository="kbReplacementRepository??undefined" :kb-configuration-repository="kbConfigurationRepository??undefined" :kb-index-repository="kbIndexRepository??undefined" :model-access-repository="modelAccessRepository" :cost-repository="costRepository" :usage-repository="usageRepository" :child-scope-report-read="childScopeReportRead" :tools-repository="toolsRepository" :artifacts-repository="artifactsRepository" :mentions-repository="mentionsRepository" :guardrails-repository="guardrailsRepository" :skills-repository="skillsRepository" :memory-catalog-repository="memoryCatalogRepository??undefined" :memory-capability-repository="memoryCapabilityRepository??undefined" :personal-repository="personalRepository??undefined" :wiki-repository="wikiRepository??undefined" :files-repository="filesRepository??undefined" :brand-assets-repository="brandAssetsRepository??undefined" :brand-profile-repository="brandProfileRepository??undefined" :tenant-id="tenant?.tenant ?? workspace.tenantLabel" :tenant-label="workspace.tenantLabel" :can-change-tenant="!!workspace.tenantAccess" :can-manage-scopes="!!workspace.scopeAdmin && !standalone && scopeManagement" :active-context="active" :scope-directory="directory" @open-scopes="openScopes" @apply-context="commit" @change-workspace="leaveWorkspace" @change-tenant="changeTenant" @sign-out="emit('signOut')" />
  <main v-else class="live-workspace-entry" aria-labelledby="live-workspace-title">
    <AcornSurfaceHeader><AcornHeading size="sm" slot="heading"><h1 id="live-workspace-title" ref="heading" tabindex="-1">{{ workspace.tenantLabel || 'Choose your workspace' }}</h1></AcornHeading><div slot="actions"><AcornButton v-if="workspace.tenantAccess" variant="ghost" size="sm"><button type="button" @click="emit('changeTenant')">Change tenant</button></AcornButton><AcornButton variant="ghost" size="sm"><button type="button" @click="emit('signOut')">Sign out</button></AcornButton></div></AcornSurfaceHeader>
    <AcornBox class="live-workspace-inset"><AcornStack>
      <!-- A refusal for access is the page's whole message: the invitation to choose a workspace would promise what the user cannot do. -->
      <AcornText v-if="!denied" size="sm"><p>{{ legacy ? legacyCopy.entry : standalone && !tenant ? 'Choose a tenant, then a scope.' : 'Choose a scope to open the workspace.' }}</p></AcornText>
      <AcornText v-if="tenant" size="sm"><p>Tenant: {{ tenant.tenant }}</p></AcornText>
      <AcornText v-if="loading" size="sm" role="status"><p>Loading workspace options…</p></AcornText>
      <AcornInlineAlert v-if="denied" tone="warning" announcement="assertive"><div data-acorn-inline-alert-message><p>{{ error }}</p></div><div v-if="canChoose" data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" @click="leaveWorkspace">Choose another workspace</button></AcornButton></div></AcornInlineAlert>
      <AcornText v-else-if="error" size="sm" role="alert"><p>{{ error }}</p></AcornText>
      <AcornButton v-if="error && !denied" variant="secondary" size="sm"><button type="button" @click="restore">Retry workspaces</button></AcornButton>
      <AcornButton v-if="error && !denied" variant="secondary" size="sm"><button type="button" @click="leaveWorkspace">Choose another workspace</button></AcornButton>
      <AcornForm v-if="standalone && !tenant && !loading" layout="vertical" control-size="sm"><form @submit.prevent="openTenant"><AcornStack><AcornFormField label="Tenant"><AcornSelect :value="tenantChoice || null" controlled @select-change-request="chooseTenant"><select :id="`${id}-tenant`" data-acorn-select-control><option value="" disabled>Choose a tenant</option><option v-for="option in tenants" :key="option.tenant" :value="option.tenant">{{ option.tenant }}</option></select></AcornSelect></AcornFormField><AcornButton variant="primary"><button type="submit" :disabled="!tenantChoice">Open tenant</button></AcornButton></AcornStack></form></AcornForm>
      <AcornButton v-if="workspace.scopeAdmin && !standalone && scopeManagement && !loading && !denied" variant="secondary" size="sm"><button type="button" @click="openScopes">Manage scopes</button></AcornButton>
      <ScopePickerForm v-if="!loading && !error && (!standalone || tenant)" :directory="directory" initial :allow-provider-selection="standalone" :initial-action-label="initialActionLabel()" @apply="commit" @denied="refusedByDirectory" />
    </AcornStack></AcornBox>
  </main>
</template>
<style scoped>
.live-workspace-entry { block-size: 100%; overflow: auto; }
.live-workspace-inset { max-inline-size: 560px; }
</style>

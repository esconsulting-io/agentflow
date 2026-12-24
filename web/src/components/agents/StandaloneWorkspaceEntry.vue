<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import { holdStartupWhile } from "../../composables/startup-readiness";
import { useLazyComponents } from "../../composables/lazy-component";
import {retireSdkKbAvailabilitySession} from '../../lib/sdk-kb-availability';
import {retireSdkKbRecoverySession} from '../../lib/sdk-kb-recovery';
import { AcornBox, AcornButton, AcornSelect, AcornStack, AcornSurfaceHeader } from "@es-agentflow/acorn-ui-vue";
import type { SelectChangeRequestDetail, SelectElement } from "@es-agentflow/acorn-ui-vue";
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, useId } from "vue";
import {retireSdkPersonalSession} from '../../lib/sdk-personal-context';
import {retireSdkMemoryCapabilitySession} from '../../lib/sdk-memory-capability';
import {retireSdkMemoryCatalogSession} from '../../lib/sdk-memory-catalog';
import {retireSdkWikiSession} from '../../lib/sdk-wiki-repository';
import {retireSdkBrandSession} from '../../lib/sdk-brand-assets';
import {retireSdkFilesSession} from '../../lib/sdk-workspace-files';
import { retireSdkCostSession } from "../../lib/sdk-cost-repository";
import { retireSdkUsageSession } from "../../lib/sdk-usage-repository";
import { retireSdkToolsSession } from "../../lib/sdk-tools-repository";
import { retireSdkArtifactsSession } from "../../lib/sdk-artifacts-repository";
import { retireSdkSkillsSession } from "../../lib/sdk-skills-repository";
import { retireSdkGuardrailsSession } from "../../lib/sdk-guardrails-repository";
import { retireSdkMentionsSession } from "../../lib/sdk-mentions-repository";
import {retireSdkChatSession} from '../../lib/sdk-chat-repository';
import { isTaggingModelRoute, topicsPath } from "../../lib/conversation-topics";
import { topicAnalyticsPath } from "../../lib/topic-analytics";
import { agentsPath } from "../../lib/agents";
import { parseExplorerRoute } from "../../lib/admin-explorer-route";
import { AccessFailure, legacyCopy } from "../../lib/standalone-access";
import type { MemberAgent, ScopeBranch, ScopeOption, TenantOption } from "../../lib/standalone-access";
import type { AuthenticatedWorkspace } from "../../lib/types";
import { AcornHeading, AcornText } from "../AcornTypography";
import type { ChatConfigurationRepository } from '../../lib/chat-configuration';
import { chatConfigurationPath } from "../../lib/workspace-navigation";
import { createSdkChatConfigurationRepository } from '../../lib/sdk-chat-configuration-repository';
import LiveAgentsEntry from "./LiveAgentsEntry.vue";
import { evaluationsPath } from "../../lib/evaluations/contracts";
import { createSdkEvaluationsRepository } from "../../lib/evaluations/sdk-repository";
import EvaluationWorkspaceLayout from "../lab/evaluations/EvaluationWorkspaceLayout.vue";

const { lazy } = useLazyComponents();
const ChatConfigurationWorkspace = lazy(() => import('../chat-configuration/ChatConfigurationWorkspace.vue'));
const EvaluationsWorkspace = lazy(() => import('../lab/evaluations/EvaluationsWorkspace.vue'));

const props = defineProps<{ workspace: AuthenticatedWorkspace }>();
const emit = defineEmits<{ signOut: [] }>();
const access = props.workspace.tenantAccess!;
const id = useId();
const tenants = shallowRef<TenantOption[]>([]);
const tenantChoice = ref<string | null>(null);
const activeTenant = shallowRef<TenantOption | null>(null);
const analyticsDenied = computed(() => activeTenant.value?.role === "member" && window.location.pathname === topicAnalyticsPath);
const memberChat = shallowRef<ChatConfigurationRepository | null>(null);
const memberClient = shallowRef<ReturnType<typeof access.adminClient> | null>(null);
const memberChatLink = computed(() => `${chatConfigurationPath}?${new URLSearchParams({ tenant: activeTenant.value?.tenant ?? '' })}`);
const adminWorkspace = shallowRef<AuthenticatedWorkspace | null>(null);
const memberEvaluations = shallowRef<ReturnType<typeof createSdkEvaluationsRepository> | null>(null);
const location = ref(new URL(window.location.href));
const topicsDenied = computed(() => activeTenant.value?.role === "member" && location.value.pathname === topicsPath);
const taggingModelDenied = computed(() => activeTenant.value?.role === "member" && isTaggingModelRoute(location.value.pathname, location.value.search));
function updateMemberLocation() { location.value = new URL(window.location.href); }
function memberLink(path: string) {
  const target = new URL(path, window.location.origin);
  if (activeTenant.value) target.searchParams.set("tenant", activeTenant.value.tenant);
  return target.pathname + target.search + target.hash;
}
function navigateMember(path: string, replace = false) {
  if (new URL(path, window.location.origin).pathname !== evaluationsPath) { window.location.assign(memberLink(path)); return; }
  const next = memberLink(path);
  if (replace) window.history.replaceState(window.history.state, "", next);
  else window.history.pushState(window.history.state, "", next);
  updateMemberLocation();
}
function openMemberEvaluations(tenant: TenantOption) {
  memberEvaluations.value?.retire();
  // Member sessions can evaluate in the tenant authorized by their user token. A team runtime token is not tenant-wide.
  memberEvaluations.value = createSdkEvaluationsRepository({ client: props.workspace.agentflow, admin: false, expectedTenant: tenant.tenant });
  updateMemberLocation();
}
const branches = shallowRef<ScopeBranch[]>([]);
const selected = shallowRef<ScopeOption[]>([]);
const agents = shallowRef<MemberAgent[] | null>(null);
const loading = ref(true);
const error = ref<string | null>(null);
const leaf = computed(() => selected.value.at(-1));
const explorerDenied = computed(() => activeTenant.value?.role === "member" && Boolean(parseExplorerRoute(window.location.pathname)));
const canOpen = computed(() => leaf.value && !leaf.value.disabled &&
  branches.value[0]?.levels[selected.value.length - 1]?.can_enter === true);
const fixed = ref(false);
const waiting = ref(false);
let retryTimer: ReturnType<typeof setTimeout>;
function linkedScope() {
  const params = new URLSearchParams(window.location.search);
  return ["provider", "scopeType", "scopeId"].some(key => params.has(key));
}
function showBranch(branch: ScopeBranch) {
  branches.value = [branch];
  if (linkedScope()) error.value = "This scope link can’t be verified. Choose an available scope again.";
}
let pending: AbortController | undefined;

async function run(operation: (signal: AbortSignal) => Promise<void>) {
  pending?.abort();
  const request = pending = new AbortController();
  loading.value = true;
  error.value = null;
  try {
    await operation(request.signal);
  } catch (cause) {
    if (request.signal.aborted) return;
    error.value = cause instanceof AccessFailure ? cause.message : "Couldn’t load this workspace. Check your access and try again.";
    if (cause instanceof AccessFailure && cause.retryAfter) {
      waiting.value = true;
      retryTimer = setTimeout(() => { waiting.value = false; }, cause.retryAfter * 1000);
    }
  } finally {
    if (pending === request) loading.value = false;
  }
}

function clearWorkspace(resetRoute = false) {
  clearTimeout(retryTimer);
  waiting.value = false;
  pending?.abort();
  pending = undefined;
  memberChat.value?.retire?.();
  memberChat.value = null;
  memberClient.value = null;
  memberEvaluations.value?.retire();
  memberEvaluations.value = null;
  adminWorkspace.value = null;
  fixed.value = false;
  activeTenant.value = null;
  branches.value = [];
  selected.value = [];
  agents.value = null;
  if (resetRoute) window.history.replaceState(window.history.state, "", agentsPath);
  updateMemberLocation();
}

function loadTenants(resetRoute = false) {
  clearWorkspace(resetRoute);
  tenants.value = [];
  tenantChoice.value = null;
  return run(async signal => {
    const options = await access.tenants(signal, branch => {
      signal.throwIfAborted();
      if (new URLSearchParams(window.location.search).has("tenant")) {
        throw new AccessFailure("This tenant link can’t be verified. Open your signed-in workspace instead.");
      }
      fixed.value = true;
      showBranch(branch);
    });
    signal.throwIfAborted();
    tenants.value = options;
    const params = new URLSearchParams(window.location.search);
    if (params.getAll("tenant").length > 1) throw new AccessFailure("This link specifies more than one tenant. Choose again.");
    const requested = params.get('tenant');
    if (requested) {
      const selected = options.find(option => option.tenant === requested);
      if (!selected) { error.value = 'This tenant is not available to your account. Choose an authorized tenant.'; return; }
      tenantChoice.value = selected.tenant;
      await activateTenant(selected, signal);
    }
  });
}

function changeTenant() {
  void loadTenants(true);
}

function chooseTenant(event: CustomEvent<SelectChangeRequestDetail>) {
  tenantChoice.value = tenants.value.find(option => option.tenant === event.detail.value)?.tenant ?? null;
  (event.currentTarget as SelectElement).value = tenantChoice.value;
}

async function activateTenant(tenant: TenantOption, signal: AbortSignal) {
  signal.throwIfAborted();
  activeTenant.value = tenant;
  const url = new URL(window.location.href);
  url.searchParams.set('tenant', tenant.tenant);
  window.history.replaceState(window.history.state, '', url.pathname + url.search + url.hash);
  if (tenant.role === "member" && linkedScope() && url.pathname !== agentsPath && url.pathname !== "/") {
    error.value = "This scope link can’t be verified. Choose an available scope again.";
    return;
  }
  if (tenant.role === "admin") {
    adminWorkspace.value = {
      ...props.workspace,
      agentflow: access.adminClient(tenant.tenant),
      operationSession: props.workspace.agentflow,
      tenantLabel: tenant.tenant,
      tenantRole: tenant.role,
      scopeAdmin: access.scopeAdmin(tenant.tenant),
      // Core's standalone access listed this user as the tenant's admin. What the sign-in token grants says nothing
      // about that role, so agent access is left unknown (P16): the page offers management and Core decides each request.
      scopes: null,
    };
    loading.value = false;
    error.value = null;
  } else if (url.pathname === evaluationsPath) {
    openMemberEvaluations(tenant);
  } else if (!analyticsDenied.value && !explorerDenied.value && !topicsDenied.value && !taggingModelDenied.value) {
    if (url.pathname === chatConfigurationPath) {
      if (['provider', 'scopeType', 'scopeId'].some(key => url.searchParams.has(key))) {
        error.value = 'This link needs tenant admin access to inspect hierarchy settings.';
        return;
      }
      // The client selects the authorized tenant. Core still decides each request from the bearer.
      memberClient.value = access.adminClient(tenant.tenant);
      memberChat.value = createSdkChatConfigurationRepository({ client: memberClient.value, session: props.workspace.agentflow, member: true });
      return;
    }
    const branch = await access.scopes(tenant.tenant, signal);
    signal.throwIfAborted();
    showBranch(branch);
  }
}

function openTenant() {
  const choice = tenantChoice.value;
  if (!choice || loading.value) return;
  clearWorkspace();
  void run(async signal => {
    const options = await access.tenants(signal);
    signal.throwIfAborted();
    tenants.value = options;
    const selected = options.find(option => option.tenant === choice);
    if (!selected) { error.value = 'This tenant is not available to your account. Choose an authorized tenant.'; return; }
    await activateTenant(selected, signal);
  });
}

function canSelect(branch: ScopeBranch, index: number, item: ScopeOption) {
  return !item.disabled || branch.legacy || index + 1 < branch.levels.length;
}

function chooseScope(index: number, event: CustomEvent<SelectChangeRequestDetail>) {
  const tenant = activeTenant.value;
  if ((!tenant && !fixed.value) || waiting.value) return;
  if (linkedScope()) {
    const url = new URL(window.location.href);
    for (const key of ["provider", "scopeType", "scopeId"]) url.searchParams.delete(key);
    window.history.replaceState(window.history.state, "", url);
  }
  const branch = branches.value[index];
  const option = branch?.items.find(item => item.ref.scope_id === event.detail.value && canSelect(branch, index, item));
  (event.currentTarget as SelectElement).value = option?.ref.scope_id ?? null;
  selected.value = [...selected.value.slice(0, index), ...(option ? [option] : [])];
  branches.value = branches.value.slice(0, index + 1);
  agents.value = null;
  void run(async signal => {
    if (!option || index + 1 >= branch.levels.length) return;
    const children = await access.scopes(tenant?.tenant, signal, option.ref, branches.value[0]);
    signal.throwIfAborted();
    branches.value = [...branches.value, children];
  });
}

function openScope() {
  const tenant = activeTenant.value;
  if ((!tenant && !fixed.value) || !canOpen.value || waiting.value || loading.value) return;
  const choices = selected.value;
  agents.value = null;
  void run(async signal => {
    const result = await access.openMemberScope(tenant?.tenant, choices, signal, branches.value[0]);
    signal.throwIfAborted();
    agents.value = result;
  });
}

function restoreLocation() {
  if (location.value.search !== window.location.search && !memberEvaluations.value) void loadTenants();
  else updateMemberLocation();
}
onMounted(() => { window.addEventListener("popstate", restoreLocation); void loadTenants(); });
onBeforeUnmount(() => { memberChat.value?.retire?.(); clearTimeout(retryTimer); window.removeEventListener("popstate", restoreLocation); memberEvaluations.value?.retire(); pending?.abort(); retireSdkCostSession(props.workspace.agentflow); retireSdkUsageSession(props.workspace.agentflow); retireSdkToolsSession(props.workspace.agentflow); retireSdkArtifactsSession(props.workspace.agentflow); retireSdkMentionsSession(props.workspace.agentflow); retireSdkGuardrailsSession(props.workspace.agentflow); retireSdkSkillsSession(props.workspace.agentflow); retireSdkMemoryCatalogSession(props.workspace.agentflow);retireSdkMemoryCapabilitySession(props.workspace.agentflow);retireSdkPersonalSession(props.workspace.agentflow); retireSdkWikiSession(props.workspace.agentflow);retireSdkFilesSession(props.workspace.agentflow);retireSdkBrandSession(props.workspace.agentflow);retireSdkKbRecoverySession(props.workspace.agentflow);retireSdkKbAvailabilitySession(props.workspace.agentflow); retireSdkChatSession(props.workspace.agentflow); });
holdStartupWhile(() => loading.value);
</script>

<template>
  <LiveAgentsEntry v-if="adminWorkspace && activeTenant" :key="activeTenant.tenant" :workspace="adminWorkspace" :verified-tenant="activeTenant"
    @change-tenant="changeTenant" @sign-out="emit('signOut')" />
  <EvaluationWorkspaceLayout v-else-if="memberEvaluations && activeTenant && location.pathname === evaluationsPath">
    <EvaluationsWorkspace :key="memberEvaluations.key" :repository="memberEvaluations"
      :search="location.search" :hash="location.hash" :pages="[]" :link="memberLink" @navigate="navigateMember">
      <template #workspace-actions>
        <AcornButton variant="secondary" size="sm"><button type="button" @click="changeTenant">Change tenant</button></AcornButton>
        <AcornButton variant="ghost" size="sm"><button type="button" @click="emit('signOut')">Sign out</button></AcornButton>
      </template>
    </EvaluationsWorkspace>
  </EvaluationWorkspaceLayout>
  <main v-else class="standalone-workspace" aria-labelledby="standalone-workspace-title">
    <AcornSurfaceHeader>
      <AcornHeading size="sm" slot="heading"><h1 id="standalone-workspace-title">{{ analyticsDenied ? 'Analytics' : explorerDenied ? 'Explorer' : memberChat ? 'Chat Configuration' : fixed ? 'Your workspace' : activeTenant?.tenant || 'Choose your tenant' }}</h1></AcornHeading>
      <div slot="actions" class="workspace-scope-actions">
        <AcornButton v-if="activeTenant" variant="ghost" size="sm"><button type="button" @click="changeTenant">Change tenant</button></AcornButton>
        <AcornButton variant="ghost" size="sm"><button type="button" @click="emit('signOut')">Sign out</button></AcornButton>
      </div>
    </AcornSurfaceHeader>
    <AcornBox :class="{ 'standalone-workspace-inset': !memberChat }">
      <AcornStack>
        <LoadingStatus v-if="loading" message="Loading workspace access…" />
        <AcornText v-if="error" size="sm" role="alert"><p>{{ error }}</p></AcornText>
        <AcornButton v-if="error" variant="secondary" size="sm"><button type="button" :disabled="waiting" @click="loadTenants(true)">{{ fixed ? "Choose again" : "Choose a tenant again" }}</button></AcornButton>
        <template v-if="!activeTenant && !fixed && !loading && !error">
          <template v-if="tenants.length">
          <div class="workspace-scope-field">
            <label :for="`${id}-tenant`">Tenant</label>
            <AcornSelect size="sm" :value="tenantChoice" controlled @select-change-request="chooseTenant">
              <select :id="`${id}-tenant`" data-acorn-select-control>
                <option value="" disabled>Choose a tenant</option>
                <option v-for="tenant in tenants" :key="tenant.tenant" :value="tenant.tenant">
                  {{ tenant.tenant }} · {{ tenant.role === 'admin' ? 'Admin' : 'Member' }}
                </option>
              </select>
            </AcornSelect>
          </div>
          <AcornButton variant="primary" size="sm"><button type="button" :disabled="!tenantChoice" @click="openTenant">Open tenant</button></AcornButton>
          </template>
          <AcornText v-else size="sm"><p>You don’t have access to any tenants.</p></AcornText>
        </template>
        <AcornText v-if="analyticsDenied" size="sm" role="status"><p>Only tenant administrators can view topic analytics.</p></AcornText>
        <AcornText v-else-if="explorerDenied" size="sm"><p>Only tenant administrators can review conversations.</p></AcornText>
        <AcornText v-else-if="topicsDenied" size="sm" role="status"><p>Only tenant administrators can manage topics.</p></AcornText>
        <AcornText v-else-if="taggingModelDenied" size="sm" role="status"><p>Only tenant administrators can configure the tagging model.</p></AcornText>
        <ChatConfigurationWorkspace v-else-if="memberChat" :key="memberChat.key" :repository="memberChat" />
        <template v-else-if="(fixed || activeTenant?.role === 'member') && branches.length">
          <AcornButton v-if="activeTenant" variant="secondary" size="sm"><a :href="memberChatLink">Chat Configuration</a></AcornButton>
          <AcornButton v-if="activeTenant" variant="secondary" size="sm"><a :href="memberLink(evaluationsPath)" @click.prevent="openMemberEvaluations(activeTenant); navigateMember(evaluationsPath)">Evaluations</a></AcornButton>
          <AcornStack role="group" aria-label="Choose agent scope">
          <AcornText size="sm"><p>{{ branches[0].legacy ? legacyCopy.choose : 'Choose a scope to see its available agents.' }}</p></AcornText>
          <AcornText v-if="!branches[0].items.length" size="sm"><p>{{ branches[0].legacy ? legacyCopy.empty : 'You don’t have access to any scopes.' }}</p></AcornText>
          <AcornText v-if="branches.some(branch => branch.truncated)" role="status" size="sm"><p>Only the first 500 choices are shown. Some scopes are missing.</p></AcornText>
          <AcornText v-if="branches.length > 1 && !branches.at(-1)?.items.length && !branches[0].legacy" role="status" size="sm"><p>No visible choices under {{ leaf?.display_name }}.</p></AcornText>
          <div v-for="(branch, index) in branches" v-show="branch.items.length" :key="index" class="workspace-scope-field">
            <label :for="`${id}-scope-${index}`">{{ branch.levels[index].label }}</label>
            <AcornSelect size="sm" :value="selected[index]?.ref.scope_id ?? null" controlled @select-change-request="chooseScope(index, $event)">
              <select :id="`${id}-scope-${index}`" :disabled="waiting" data-acorn-select-control>
                <option value="">Choose {{ branch.levels[index].label.toLowerCase() }}</option>
                <option v-for="item in branch.items" :key="item.ref.scope_id" :value="item.ref.scope_id" :disabled="!canSelect(branch, index, item)">
                  {{ !branch.legacy && index ? selected[index - 1].display_name + ' / ' : '' }}{{ item.display_name }}{{ item.disabled && canSelect(branch, index, item) ? ' · Browse only' : '' }}
                </option>
              </select>
            </AcornSelect>
          </div>
          <AcornButton variant="primary" size="sm"><button type="button" :disabled="!canOpen || loading || waiting" @click="openScope">Open scoped agents</button></AcornButton>
          </AcornStack>
          <section v-if="agents !== null" aria-labelledby="standalone-member-agents">
            <AcornHeading size="sm"><h2 id="standalone-member-agents">Agents in {{ leaf?.display_name }}</h2></AcornHeading>
            <AcornText v-if="!agents.length" size="sm"><p>No agents are available in this scope.</p></AcornText>
            <ul v-else><li v-for="agent in agents" :key="agent.id"><AcornText size="sm"><span>{{ agent.name }}</span></AcornText></li></ul>
          </section>
        </template>
      </AcornStack>
    </AcornBox>
  </main>
</template>

<style scoped>
.standalone-workspace { block-size: 100%; overflow: auto; }
.standalone-workspace-inset { max-inline-size: 560px; }
</style>

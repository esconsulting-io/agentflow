<script setup lang="ts">
import { computed, inject, onBeforeUnmount, defineAsyncComponent, nextTick, onMounted, provide, ref, shallowReactive, shallowRef, watch } from "vue";
import { standaloneSetup, workspaceHost } from "./elements/host";
import SignInView from "./components/SignInView.vue";
import CallbackView from "./components/CallbackView.vue";
import StartupLoadingView from "./components/StartupLoadingView.vue";
import DeploymentNotice from "./components/DeploymentNotice.vue";
import { startupLoadingKey, startupReadsKey } from "./composables/startup-readiness";
import { AsyncChunkError } from "./composables/lazy-component";
import {MCP_CALLBACK_PATH} from "./lib/mcp-oauth";
import {modelAccessPath} from "./lib/model-access";
import {chatPath} from './lib/chat-replay';
import { completeCallback, restoreWorkspace, sessionSignInKey, signIn, signOut } from "./lib/auth";
import { agentsPath, parseAgentsRoute } from "./lib/agents";
import type { AgentsRepository } from "./lib/agents";
import { isAdminSurfacePath } from "./lib/admin-surface-routes";
import { scopesPath } from "./lib/standalone-access";
import { authIsConfigured, loadRuntimeConfig } from "./lib/runtime";
import type { RuntimeConfig } from "./lib/runtime-config";
import type { ScopeDirectory, WorkspaceContext } from "./lib/workspace-scope";
import type { AuthenticatedWorkspace } from "./lib/types";

const host = inject(workspaceHost, null);
const isHostPage = (path: string) => Boolean(host?.runtime.match(path));
const client = host?.runtime.signInClient;
const ArtifactDemoSetup = inject(standaloneSetup, undefined);
const artifactDemo = new URLSearchParams(window.location.search).get("artifactDemo") === "1";

const McpOauthCallback = defineAsyncComponent({
  loader: () => import("./components/tools/McpOauthCallback.vue"),
  errorComponent: AsyncChunkError,
  onError(_error, retry, fail, attempts) {
    if (attempts <= 1) retry();
    else fail();
  },
});
const previewEntry = shallowRef<typeof import("./components/agents/AgentsWorkspace.vue")["default"]>();
const standaloneEntry = shallowRef<typeof import("./components/agents/StandaloneWorkspaceEntry.vue")["default"]>();
const chatEntry = shallowRef<typeof import("./components/chat/MemberWorkspace.vue")["default"]>();
const liveEntry = shallowRef<typeof import("./components/agents/LiveAgentsEntry.vue")["default"]>();
function preloadRouteChunk(pathname: string) {
  if (host?.runtime.allowed(pathname) === false) return;
  let promise: Promise<unknown> | null = null;
  if (pathname === "/chat" || pathname.startsWith("/chat/")) promise = import("./components/chat/ChatWorkspace.vue");
  else if (pathname === "/configuration/usage" || pathname.startsWith("/configuration/usage/")) promise = import("./components/usage/UsageWorkspace.vue");
  else if (pathname === "/configuration/cost" || pathname.startsWith("/configuration/cost/")) promise = import("./components/cost/CostWorkspace.vue");
  else if (pathname === "/configuration/tools" || pathname.startsWith("/configuration/tools/")) promise = import("./components/tools/ToolsPage.vue");
  else if (pathname === "/configuration/artifacts" || pathname.startsWith("/configuration/artifacts/")) promise = import("./components/artifacts/ArtifactsWorkspace.vue");
  else if (pathname === "/configuration/skills" || pathname.startsWith("/configuration/skills/")) promise = import("./components/skills/SkillsWorkspace.vue");
  else if (pathname === "/configuration/guardrails" || pathname.startsWith("/configuration/guardrails/")) promise = import("./components/guardrails/GuardrailsPage.vue");
  else if (pathname === "/configuration/mentions" || pathname.startsWith("/configuration/mentions/")) promise = import("./components/mentions/MentionsWorkspace.vue");
  else if (pathname === "/configuration/chat" || pathname.startsWith("/configuration/chat/")) promise = import("./components/chat-configuration/ChatConfigurationWorkspace.vue");
  else if (pathname === "/configuration/scopes" || pathname.startsWith("/configuration/scopes/")) promise = import("./components/scopes/ScopeManagementPage.vue");
  else if (pathname === "/context/knowledge-bases" || pathname.startsWith("/context/knowledge-bases/")) promise = import("./components/knowledge-bases/KnowledgeBasesWorkspace.vue");
  else if (pathname === "/context/files" || pathname.startsWith("/context/files/")) promise = import("./components/context/FilesWorkspace.vue");
  else if (pathname === "/context/wiki" || pathname.startsWith("/context/wiki/")) promise = import("./components/context/WikiWorkspace.vue");
  else if (pathname === "/context/about-you" || pathname.startsWith("/context/about-you/")) promise = import("./components/context/PersonalContextPage.vue");
  else if (pathname === "/context/brand" || pathname.startsWith("/context/brand/")) promise = import("./components/context/BrandWorkspace.vue");
  else if (pathname === "/context/memory" || pathname.startsWith("/context/memory/")) promise = import("./components/context/MemoryWorkspace.vue");
  else if (pathname === "/lab/evaluations" || pathname.startsWith("/lab/evaluations/")) promise = import("./components/lab/evaluations/EvaluationsWorkspace.vue");
  else if (pathname === "/lab/explorer" || pathname.startsWith("/lab/explorer/")) promise = import("./components/lab/explorer/AdminExplorerWorkspace.vue");
  else if (pathname === "/lab/topics" || pathname.startsWith("/lab/topics/")) promise = import("./components/topics/TopicsPage.vue");
  else if (pathname === "/lab/analytics" || pathname.startsWith("/lab/analytics/")) promise = import("./components/lab/TopicAnalyticsPage.vue");
  else if (pathname === "/lab" || pathname.startsWith("/lab/")) promise = import("./components/lab/AgentLabWorkspace.vue");
  void promise?.catch(() => {});
}
const demoRepository = shallowRef<AgentsRepository | null>(null);
const demoContext = shallowRef<WorkspaceContext | null>(null);
const demoScopeDirectory = shallowRef<ScopeDirectory | null>(null);
const demoWorkspaceRepositories = shallowRef<typeof import("./components/agents/demo-workspace-repositories") | null>(null);
const demoRepositories = new Map<string, AgentsRepository>();
async function applyDemoContext(context: WorkspaceContext) {
  const key = JSON.stringify([context.provider.provider_id, context.path?.scope]);
  let repository = demoRepositories.get(key);
  if (!repository) {
    // Preview honours the Knowledge Bases setting as a live workspace does (P16): the section is left out when it is
    // turned off. Loaded on demand, like the workspace itself, so the sign-in page does not carry the SDK it imports.
    const [{ withAccess }, { createDemoAgentsRepository }] = await Promise.all([
      import("./lib/agents/access"),
      import("./lib/demo-agents-repository"),
    ]);
    repository = withAccess(createDemoAgentsRepository(fetch, context), { manage: true, knowledgeBases: config.value?.agentflow.features?.knowledgeBases !== false });
    demoRepositories.set(key, repository);
  }
  demoContext.value = context;demoRepository.value = repository;
}
const liveWorkspace = shallowRef<AuthenticatedWorkspace | null>(null);
let sessionRequest = 0;

const config = shallowRef<RuntimeConfig | null>(null);
const chatOnly = computed(() => config.value?.agentflow.workspace === "chat");
const loading = ref(true);
const pending = ref(false);
provide(sessionSignInKey, { start: startSignIn, pending });
const error = ref<string | null>(null);
watch(error, message => { if (message) host?.failed(); });
const available = computed(() => config.value !== null && authIsConfigured(config.value));
const incoming = new URL(window.location.href);
const mcpCallbackActive=ref(incoming.pathname===MCP_CALLBACK_PATH);
const responseKeys = ["code", "state", "error", "error_description", "token", "access_token", "id_token"];
const callbackHint = !mcpCallbackActive.value && incoming.pathname !== "/" && responseKeys.some((key) =>
  incoming.searchParams.has(key) || new URLSearchParams(incoming.hash.slice(1)).has(key));
const workspaceRequested = ref(!callbackHint && (isHostPage(incoming.pathname) || /^\/(configuration|lab|context|chat)(?:\/|$)/.test(incoming.pathname)));
const demoWorkspace = computed(() => workspaceRequested.value && config.value?.mode === "preview" && demoRepository.value !== null);
const startupComplete = ref(false);
const startupLoading = computed(() => !mcpCallbackActive.value && !startupComplete.value);
const startupLogoVisible = ref(false);
const startupLogoDelayMs = 400;
const startupReads = shallowReactive(new Set<symbol>());
provide(startupReadsKey, startupReads);
provide(startupLoadingKey, startupLoading);

watch(startupLoading, (loading, _previous, onCleanup) => {
  startupLogoVisible.value = false;
  if (!loading) return;
  const timer = window.setTimeout(() => {
    if (startupLoading.value) startupLogoVisible.value = true;
  }, startupLogoDelayMs);
  onCleanup(() => window.clearTimeout(timer));
}, { immediate: true });

function canFinishStartup() {
  return startupLoading.value && !loading.value && startupReads.size === 0;
}

watch(canFinishStartup, async ready => {
  if (!ready) return;
  await nextTick();
  if (canFinishStartup()) {
    startupComplete.value = true;
    host?.ready();
  }
}, { flush: "post" });
const callbackPhase = ref<"none" | "pending" | "complete">(callbackHint ? "pending" : "none");
let callbackAttempted = false;

if (callbackHint||mcpCallbackActive.value) window.history.replaceState(null, document.title, "/");

async function loadConfiguration() {
  const request = ++sessionRequest;
  loading.value = true;
  error.value = null;
  config.value = null;
  liveWorkspace.value = null;
  try {
    const loaded = await loadRuntimeConfig();
    if (request !== sessionRequest) return;
    config.value = loaded;
    if (isHostPage(loaded.auth.callbackPath) || isHostPage(loaded.auth.logoutPath) || isHostPage(MCP_CALLBACK_PATH)) {
      throw new Error("A host page conflicts with a callback path.");
    }
    demoRepositories.clear();
    demoRepository.value = null;
    if (config.value.mode === "local") {
      const [{ createLocalWorkspace }, entry] = await Promise.all([
        import("./lib/local-workspace"), import("./components/agents/LiveAgentsEntry.vue"),
      ]);
      if (request !== sessionRequest) return;
      workspaceRequested.value = true;
      if (window.location.pathname === "/" && !isHostPage("/")) window.history.replaceState(null, document.title, "/chat" + incoming.search + incoming.hash);
      liveWorkspace.value = createLocalWorkspace(config.value, window.location.origin);
      liveEntry.value = entry.default;
      preloadRouteChunk(window.location.pathname);
      return;
    }
    if (config.value.mode === "live" && chatOnly.value) {
      document.title = config.value.app.name;
      mcpCallbackActive.value = false;
      if (incoming.pathname !== config.value.auth.callbackPath) {
        window.history.replaceState(null, document.title, chatPath);
        workspaceRequested.value = true;
      }
    }
    if (config.value.mode === "live" && config.value.agentflow.tenantMode === "fixed" && incoming.pathname === "/" && !isHostPage("/")) {
      window.history.replaceState(null, document.title, "/chat" + incoming.search + incoming.hash);
      workspaceRequested.value = true;
    }
    if (config.value.mode === "preview") {
      if (workspaceRequested.value || mcpCallbackActive.value) preloadRouteChunk(incoming.pathname);
      const previewWorkspacePromise = workspaceRequested.value || mcpCallbackActive.value
        ? Promise.all([
          import("./components/agents/AgentsWorkspace.vue"),
          import("./components/agents/demo-workspace-repositories"),
        ])
        : null;
      void previewWorkspacePromise?.catch(() => {});
      const demoScope = await import("./lib/demo-scope-directory");
      if (request !== sessionRequest) return;
      demoScopeDirectory.value = demoScope.demoScopeDirectory;
      let context = demoScope.defaultDemoContext;
      const scopeKeys = ["provider", "scopeType", "scopeId"];
      const params = incoming.searchParams;
      const scopedPreview = isAdminSurfacePath(incoming.pathname) ||
        parseAgentsRoute(incoming.pathname).kind !== "other" ||
        /^\/(configuration\/tools|chat)(?:\/|$)/.test(incoming.pathname);
      if (scopedPreview && scopeKeys.some(key => params.has(key))) {
        const providerId = params.get("provider"), scopeType = params.get("scopeType"), scopeId = params.get("scopeId");
        if (!providerId || !scopeType || (scopeType === "tenant" ? params.has("scopeId") : !scopeId) ||
            scopeKeys.some(key => params.getAll(key).length > 1)) throw new Error("Invalid preview workspace selection.");
        const signal = new AbortController().signal;
        const provider = (await demoScope.demoScopeDirectory.providers(signal)).find(item => item.provider_id === providerId);
        if (!provider) throw new Error("Unknown preview workspace provider.");
        context = await demoScope.demoScopeDirectory.resolve(provider, scopeType === "tenant" ? null : {
          provider: provider.provider_id, scope_type: scopeType, scope_id: scopeId!,
        }, signal);
      }
      await applyDemoContext(context);
      if (request !== sessionRequest) return;
      if (previewWorkspacePromise) {
        const [workspaceModule, demoReposModule] = await previewWorkspacePromise;
        if (request !== sessionRequest) return;
        demoWorkspaceRepositories.value = demoReposModule;
        previewEntry.value = workspaceModule.default;
      }
    }
    const prefetchStandalone = Boolean(config.value.agentflow.tenantSwitching);
    let prefetchedEntry: Promise<
      typeof import("./components/agents/StandaloneWorkspaceEntry.vue") | typeof import("./components/agents/LiveAgentsEntry.vue")
    > | null = null;
    if (incoming.pathname === config.value.auth.callbackPath && !callbackAttempted) {
      callbackAttempted = true;
      window.history.replaceState(null, document.title, "/");
      if (available.value) {
        callbackPhase.value = "pending";
        if (config.value.mode === "live" && !chatOnly.value) {
          prefetchedEntry = prefetchStandalone
            ? import("./components/agents/StandaloneWorkspaceEntry.vue")
            : import("./components/agents/LiveAgentsEntry.vue");
          void prefetchedEntry.catch(() => {});
        }
        const result = await completeCallback(config.value, incoming.href, isHostPage, client);
        if (request !== sessionRequest) return;
        if (result.status === "authenticated") {
          let returnTo = chatOnly.value ? chatPath : result.returnTo;
          if (returnTo === "/" && !isHostPage("/")) {
            if (config.value.agentflow.tenantMode === "fixed") returnTo = "/chat";
            else if (config.value.agentflow.tenantSwitching) returnTo = agentsPath;
          }
          window.history.replaceState(null, document.title, returnTo);
          const returnPath = new URL(returnTo, incoming.origin).pathname;
          workspaceRequested.value = isHostPage(returnPath) || returnTo.startsWith(agentsPath) || isAdminSurfacePath(returnPath) || [scopesPath,modelAccessPath,"/configuration/cost","/configuration/usage","/configuration/tools","/configuration/artifacts","/configuration/skills","/configuration/guardrails","/configuration/mentions","/context/knowledge-bases","/context/files","/context/wiki","/context/about-you","/context/brand","/chat",chatPath].includes(returnPath);
          callbackPhase.value = "complete";
        } else {
          callbackPhase.value = "none";
          error.value = "Sign-in could not be completed. Please sign in again.";
        }
      } else callbackPhase.value = "none";
    } else callbackPhase.value = "none";
    if (!available.value) error.value = "Sign-in is unavailable. Contact your administrator.";
    if ((mcpCallbackActive.value || workspaceRequested.value) && config.value.mode === 'live') {
      const expected = config.value;
      if (chatOnly.value) {
        const [entry, result] = await Promise.all([import("./components/chat/MemberWorkspace.vue"), restoreWorkspace(expected, client)]);
        if (request !== sessionRequest || pending.value || config.value !== expected) return;
        chatEntry.value = entry.default;
        liveWorkspace.value = result.workspace;
        if (result.error) error.value = result.error;
        return;
      }
      if (!prefetchedEntry) {
        prefetchedEntry = prefetchStandalone
          ? import("./components/agents/StandaloneWorkspaceEntry.vue")
          : import("./components/agents/LiveAgentsEntry.vue");
        void prefetchedEntry.catch(() => {});
      }
      preloadRouteChunk(window.location.pathname);
      const result = await restoreWorkspace(expected, client);
      if (request !== sessionRequest || pending.value || config.value !== expected) return;
      if (result.workspace?.tenantAccess) {
        standaloneEntry.value = (prefetchStandalone
          ? await prefetchedEntry as typeof import("./components/agents/StandaloneWorkspaceEntry.vue")
          : await import("./components/agents/StandaloneWorkspaceEntry.vue")).default;
      } else if (result.workspace) {
        liveEntry.value = (!prefetchStandalone
          ? await prefetchedEntry as typeof import("./components/agents/LiveAgentsEntry.vue")
          : await import("./components/agents/LiveAgentsEntry.vue")).default;
      }
      if (request !== sessionRequest || pending.value || config.value !== expected) return;
      liveWorkspace.value = result.workspace;
      if (result.error) error.value = result.error;
    }
  } catch {
    callbackPhase.value = "none";
    config.value = null;
    error.value = "We couldn’t load sign-in. Please try again.";
  } finally {
    loading.value = false;
  }
}

async function startSignIn() {
  if (!available.value || !config.value || pending.value) return;
  pending.value = true;
  sessionRequest++;
  error.value = null;
  try {
    await signIn(config.value, isHostPage, client);
  } catch {
    pending.value = false;
    error.value = "Sign-in could not start. Please try again.";
  }
}
async function endSession() {
  const workspace = liveWorkspace.value;sessionRequest++;liveWorkspace.value = null;
  try { if (workspace) await signOut(workspace); }
  catch { error.value = "Sign-out could not be completed. Please try signing out again."; }
}

async function returnFromMcp(result:{returnTo:string;context?:WorkspaceContext}){
  if(config.value?.mode==='preview'&&result.context){
    try{await applyDemoContext(result.context);}
    catch{error.value="We couldn’t restore the preview workspace. Please try again.";return;}
  }
  window.history.replaceState(null,document.title,result.returnTo);workspaceRequested.value=true;mcpCallbackActive.value=false;
}
onBeforeUnmount(() => { sessionRequest++; });
onMounted(loadConfiguration);
</script>

<template>
  <StartupLoadingView v-if="startupLoading && startupLogoVisible" />
  <div v-if="mcpCallbackActive || !loading || startupComplete" class="startup-destination" :class="{ 'startup-destination-noticed': config?.app.notice }" :inert="startupLoading" :aria-hidden="startupLoading || undefined">
    <DeploymentNotice v-if="config?.app.notice" :text="config.app.notice" />
    <div class="startup-content">
      <ArtifactDemoSetup v-if="ArtifactDemoSetup && artifactDemo && liveWorkspace?.tenantRole === 'admin' && config?.agentflow.tenantMode === 'fixed'" :client="liveWorkspace.agentflow" :tenant="config.agentflow.tenant!" />
      <McpOauthCallback v-if="mcpCallbackActive" :config="config" :workspace="liveWorkspace" :session-resolved="!loading" :href="incoming.href" @done="returnFromMcp" />
      <component v-else-if="previewEntry && demoWorkspace && demoRepository && demoContext && demoScopeDirectory" :is="previewEntry" :repository="demoRepository" :active-context="demoContext" :scope-directory="demoScopeDirectory" :demo-repositories="demoWorkspaceRepositories ?? undefined" @apply-context="applyDemoContext" />
      <component v-else-if="standaloneEntry && liveWorkspace?.tenantAccess && workspaceRequested" :is="standaloneEntry" :key="sessionRequest" :workspace="liveWorkspace" @sign-out="endSession" />
      <component v-else-if="chatEntry && liveWorkspace && workspaceRequested" :is="chatEntry" :workspace="liveWorkspace" @sign-out="endSession" />
      <component v-else-if="liveEntry && liveWorkspace && workspaceRequested" :is="liveEntry" :key="sessionRequest" :workspace="liveWorkspace" :knowledge-bases="config?.agentflow.features?.knowledgeBases !== false" @sign-out="endSession" />
      <template v-else-if="!startupLoading">
        <CallbackView v-if="callbackPhase === 'complete' && !error" :pending="false" />
        <SignInView v-else :product="chatOnly && config ? config.app.name : undefined" :loading="loading" :pending="pending" :available="available" :can-retry="config === null && !loading" :error="error" @sign-in="startSignIn" @retry="loadConfiguration" />
      </template>
    </div>
  </div>
</template>

<style scoped>
.startup-destination, .startup-content { block-size: 100%; }
.startup-destination-noticed { display: grid; grid-template-rows: auto minmax(0, 1fr); }

.startup-destination[inert] {
  position: fixed;
  inset: 0;
  clip-path: inset(50%);
}
</style>

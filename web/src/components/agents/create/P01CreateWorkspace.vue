<script setup lang="ts">
import { accessOf } from "../../../lib/agents/access";
import { computed, onScopeDispose, reactive, ref, watch } from "vue";
import { AcornBox, AcornButton, AcornDialog, AcornInlineAlert, AcornSurfaceHeader } from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import { agentPath, agentsPath, parseAgentsRoute } from "../../../lib/agents";
import type { CreationFlow, CreationSpecialist, CreationIdentity, CreationResult } from "../../../lib/agents/create";
import { checkUncertainCreation, createFromDraft, creationMessages, finishCreated, identityValid } from "../../../lib/agents/create";
import type { AgentCatalog } from "../../../lib/agents";
import type { CreationDrafts } from "../../../lib/agents/drafts";
import { useAgentScene, useSessionSnapshot } from "../scene-context";
import LoadingStatus from "../../LoadingStatus.vue";
import AppIcon from "../../AppIcon.vue";
import AgentCreateDialog from "./AgentCreateDialog.vue";
import P07CreateRecovery from "./P07CreateRecovery.vue";

const props = defineProps<{ region: "list" | "overlays"; focusFallback?: () => HTMLElement | null }>();
const scene = useAgentScene(), workspace = scene.workspace, creation = useSessionSnapshot(scene.creation);

const store = scene.state("p01.workspace", () => reactive({
  dialogOpen: false,
  dialogReturn: null as HTMLElement | null,
  /** Why the last Create stopped before (or after) its request. Cleared by a new draft. */
  notice: null as string | null,
  entryDenied: "",
  creating: false,
  /** The created agent whose list refresh failed; its detail is open and the list is retried from a dialog. */
  listFailedFor: null as string | null,
  refreshing: false,
  /** Agents that could be the one an uncertain create made; the user picks one or keeps the draft. */
  candidates: [] as CreationSpecialist[],
}));

const permitted = computed(() => workspace.catalogState.value === "ready" && Boolean(workspace.catalog.value?.permissions.create) && scene.repository.value.mode === "live");
const open = computed(() => creation.value.open);
const idle = computed(() => creation.value.phase === "idle" && !creation.value.busy);
const dialogRecovery = ref<InstanceType<typeof P07CreateRecovery> | null>(null);
const dialogBusy = computed(() => store.value.creating || creation.value.busy || dialogRecovery.value?.retrying === true);
const values = computed(() => creation.value.values);
const mainAgent = computed(() => workspace.catalog.value?.agents.find(agent => agent.kind === "main") ?? null);
function defaults(): Partial<CreationDrafts> {
  return {
    "config.identity": { name: "", description: "", label: "", iconColor: null },
    "config.parents": mainAgent.value ? [mainAgent.value.id] : [],
    "config.model": "",
    "resources.knowledge-bases": [],
    "resources.guardrails": { useDefaults: true, ids: [] },
  };
}
/** A fresh draft. Reopening never restores a cancelled one, and earlier errors go with it. */
function start() {
  if (creation.value.open && !scene.creation.value.cancel()) return;
  store.value.notice = null;
  store.value.candidates = [];
  scene.creation.value.start(defaults());
}
function showCreationDialog(returnFocus?: HTMLElement | null) {
  let opener = document.activeElement;
  while (opener?.shadowRoot?.activeElement) opener = opener.shadowRoot.activeElement;
  store.value.dialogReturn = returnFocus ?? (opener instanceof HTMLElement ? opener : null);
  store.value.dialogOpen = true;
}
function openCreation(returnFocus?: HTMLElement | null) {
  if (!permitted.value || dialogBusy.value || store.value.dialogOpen) return;
  if (!open.value || idle.value || creation.value.phase === "done") start();
  if (open.value) showCreationDialog(returnFocus);
}
function collectionAction(event: CustomEvent<{ id: string }>) {
  if (event.detail.id === "create") openCreation();
}
function closeCreationDialog() {
  if (dialogBusy.value) return;
  if (scene.creation.value.cancel()) store.value.notice = null;
  store.value.dialogOpen = false;
}
function changeIdentity(value: CreationIdentity) {
  if (!open.value || !idle.value || store.value.creating) return;
  store.value.notice = null;
  scene.creation.value.change("config.identity", value);
}

// ---- Create: the flow is in lib/agents/create.ts; this component renders its outcome ------------
const identity = computed(() => values.value["config.identity"] as CreationIdentity | undefined);
const uncertain = computed(() => creation.value.phase === "uncertain");
const canCreate = computed(() => open.value && idle.value && !store.value.creating && identityValid(identity.value));
function flow(): CreationFlow {
  const session = scene.creation.value, repository = scene.repository.value;
  return { session, repository, submit: () => scene.submitCreation(), knowledgeBases: accessOf(repository).knowledgeBases,
    current: () => scene.creation.value === session && scene.repository.value === repository };
}
async function settle(run: (flow: CreationFlow) => Promise<CreationResult>) {
  const state = store.value, current = flow();
  state.creating = true;state.notice = null;state.candidates = [];
  try {
    const result = await run(current);
    if (result.kind === "stale" || !current.current()) return;
    if (result.kind !== "created") {
      state.notice = result.message;
      if (result.kind === "ambiguous") state.candidates = result.candidates;
      return;
    }
    const search = workspace.route.value.search, previous = workspace.catalog.value;
    const { listRefreshed } = await finishCreated(current.session, result.id, {
      refreshCatalog: () => refreshCatalog(result.id),
      retainCreated: id => retainCreated(id, previous),
      open: id => workspace.navigateTo(agentPath(id, "config", search)),
    });
    state.listFailedFor = listRefreshed ? null : result.id;
  } catch (error) {
    if (current.current()) state.notice = `Couldn’t create the agent. ${error instanceof Error ? error.message : ""}`.trim();
  } finally { if (current.current()) state.creating = false; }
}
const create = () => { if (canCreate.value) void settle(createFromDraft); };
const checkCreated = () => { if (uncertain.value && !store.value.creating) void settle(checkUncertainCreation); };
/** After an ambiguous check: the user says which agent is the new one, or that none is. */
const chooseCreated = (id: string | null) => { if (uncertain.value && !store.value.creating) void settle(flow => checkUncertainCreation(flow, id)); };
const createdAt = (value: string) => { const date = new Date(value);return Number.isNaN(date.getTime()) ? value : date.toLocaleString(); };
async function refreshCatalog(id: string) {
  await workspace.loadCatalog();
  return workspace.catalogState.value === "ready" && Boolean(workspace.catalog.value?.agents.some(agent => agent.id === id));
}
/** The list read failed after the agent was created: keep the earlier list with the new row, so its detail opens (P07.C). */
async function retainCreated(id: string, previous: AgentCatalog | null) {
  const row = await scene.repository.value.knownAgent(id).catch(() => null);
  if (!row || !previous) return;
  workspace.catalog.value = { ...previous, agents: [...previous.agents.filter(agent => agent.id !== id), row] };
  workspace.catalogState.value = "ready";
}
async function retryList() {
  const id = store.value.listFailedFor, previous = workspace.catalog.value;
  if (!id) return;
  store.value.refreshing = true;
  try {
    if (await refreshCatalog(id)) store.value.listFailedFor = null;
    else await retainCreated(id, previous);
  } finally { store.value.refreshing = false; }
}

if (props.region === "overlays") {
  watch([() => workspace.route.value.createRequested, () => workspace.catalogState.value], ([requested, state]) => {
    if (!requested || state !== "ready") return;
    const { search } = workspace.route.value;
    const opener = document.activeElement;
    const returnFocus = opener instanceof HTMLAnchorElement && parseAgentsRoute(opener.pathname).createRequested
      ? opener : props.focusFallback?.();
    workspace.navigateTo(agentsPath + search, false, true);
    if (permitted.value) openCreation(returnFocus);
    else {
      const repository = scene.repository.value;
      store.value.entryDenied = repository.mode !== "live" ? "Agents can’t be created in this workspace."
        : accessOf(repository).manage ? "You can’t create agents in this scope." : "";
    }
  }, { immediate: true, flush: "post" });
  watch(open, isOpen => { if (!isOpen) store.value.dialogOpen = false; });
  watch(() => workspace.route.value.kind, kind => {
    if (kind === "list") return;
    store.value.dialogOpen = false;
    store.value.entryDenied = "";
    if (idle.value && open.value) scene.creation.value.cancel();
  });
  const stop = workspace.registerLeaveGuard({
    label: "the new agent",
    blocks: target => open.value && target.kind !== "done" && (creation.value.phase === "uncertain"
      ? target.kind === "leave" || store.value.dialogOpen
      : store.value.dialogOpen && idle.value && creation.value.dirty),
    mode: () => creation.value.phase === "uncertain" ? "uncertain" : undefined,
    isBusy: () => store.value.creating || creation.value.busy,
    discard: () => { if (scene.creation.value.cancel()) store.value.notice = null; },
  });
  onScopeDispose(stop);
}
</script>

<template>
  <template v-if="region === 'list'">
    <AcornInlineAlert v-if="store.entryDenied" tone="warning" announcement="polite">
      <div data-acorn-inline-alert-message><p>{{ store.entryDenied }}</p></div>
    </AcornInlineAlert>
    <P07CreateRecovery region="list" @finish-setup="showCreationDialog()" />
    <div @collection-action-request="collectionAction"><slot /></div>
  </template>

  <template v-else-if="region === 'overlays'">
    <Teleport to="body">
      <AgentCreateDialog :open="store.dialogOpen" :identity="identity" :editable="open && idle && !store.creating"
        :busy="dialogBusy" :show-submit="!uncertain && creation.phase !== 'setup'"
        :recovery-focus="dialogRecovery?.retryButton" :return-focus="store.dialogReturn" @close="closeCreationDialog"
        @change="changeIdentity" @create="create">
        <LoadingStatus v-if="store.creating && idle" message="Preparing agent defaults…" />
        <AcornInlineAlert v-if="store.notice || uncertain" tone="critical" announcement="assertive">
          <div data-acorn-inline-alert-message><p>{{ store.notice ?? creationMessages.uncertain }}</p></div>
          <div v-if="uncertain" data-acorn-inline-alert-actions>
            <template v-if="store.candidates.length">
              <AcornButton v-for="item in store.candidates" :key="item.id" variant="secondary" size="sm"><button type="button" :disabled="store.creating" @click="chooseCreated(item.id)">Open the agent created {{ createdAt(item.createdAt) }}</button></AcornButton>
              <AcornButton variant="secondary" size="sm"><button type="button" :disabled="store.creating" @click="chooseCreated(null)">None of these — keep my draft</button></AcornButton>
            </template>
            <AcornButton v-else variant="secondary" size="sm" :loading="store.creating"><button type="button" :disabled="store.creating" @click="checkCreated">Check whether it was created</button></AcornButton>
          </div>
        </AcornInlineAlert>
        <P07CreateRecovery v-if="store.dialogOpen" ref="dialogRecovery" region="create-submit" @list-refresh-failed="store.listFailedFor = $event" />
      </AgentCreateDialog>
    </Teleport>
    <P07CreateRecovery region="overlays" :dialog-open="store.dialogOpen" />
    <AcornDialog :open="store.listFailedFor !== null" controlled @dialog-open-change="!$event.detail.open && (store.listFailedFor = null)">
    <section data-acorn-dialog-content class="agents-dialog">
      <header><AcornSurfaceHeader><AcornHeading size="sm" slot="heading"><h2 data-acorn-dialog-title>Agents list not refreshed</h2></AcornHeading><AcornButton slot="dismiss" variant="ghost" size="icon-sm"><button type="button" data-acorn-dialog-close aria-label="Close dialog" :disabled="store.refreshing"><AppIcon name="action.close" data-acorn-button-icon="start" /></button></AcornButton></AcornSurfaceHeader></header>
      <div data-acorn-dialog-body><AcornBox><AcornText size="sm" role="status"><p>Agent created. The agents list couldn’t be refreshed.</p></AcornText><AcornText size="sm" tone="secondary"><p>Its details are open. Retry to update the list.</p></AcornText></AcornBox></div>
      <footer class="agents-dialog-actions"><AcornButton variant="primary" size="sm" :loading="store.refreshing"><button type="button" :disabled="store.refreshing" @click="retryList">Retry loading agents</button></AcornButton></footer>
    </section>
    </AcornDialog>
  </template>

</template>

<script setup lang="ts">
// P07 · Create, scope setup and recovery. Owner: the P07 scene session (docs/workflows/scenes/README.md).
// Mounted once per region by AgentsWorkspace.vue and create/CreateSceneMounts.vue. It owns:
//   create-submit  what follows the Create action (P01 keeps the Create and Cancel buttons), under
//                  P01's own create outcome at the top of the creation body: the progress line while
//                  the create and its scope setup run, the notice when scope setup did not finish
//                  (Retry, and Abandon behind a confirmation), and the notice for a Create P07 stopped
//   list           the agents list: that an agent's scope setup is unfinished, with the way back to
//                  it, and the one sentence after setup was recovered. Nothing in any other state
//   overlays       always mounted: the leave guard for unfinished scope setup (P08's dialog, with
//                  P07's wording), the list read that shows the created agent, and announcements
// Every state here is read from the creation session (phase, pending and completed steps, last
// outcome); the flow itself is in lib/agents/create.ts. Nothing here creates an agent.
import { computed, nextTick, onScopeDispose, reactive, ref, watch } from "vue";
import type { ConfirmationDialogActionDetail } from "@esconsulting-io/acorn-ui-elements";
import { AcornBox, AcornButton, AcornConfirmationDialog, AcornInlineAlert, AcornList, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import { agentPath, agentsPath } from "../../../lib/agents";
import { creationMessages, creationScopeLabel, creationTitle, leaveCreationSetup, resumeCreationSetup, scopeSetupPlan, setupFailure, unfinishedSetupEffect, unfinishedSetupSummary } from "../../../lib/agents/create";
import type { CreationFlow, CreationIdentity } from "../../../lib/agents/create";
import type { AgentSceneRegion } from "../scene-context";
import { useAgentScene, useSessionSnapshot } from "../scene-context";

const props = defineProps<{ region: AgentSceneRegion; dialogOpen?: boolean }>();
const emit = defineEmits<{ finishSetup: []; listRefreshFailed: [id: string] }>();
const scene = useAgentScene(), workspace = scene.workspace, creation = useSessionSnapshot(scene.creation);
const store = scene.state("p07.recovery", () => reactive({
  /** True from Retry until its outcome is known, including the read that settles an unconfirmed step. */
  retrying: false,
  /** Why the last retry sent nothing (its check failed). Cleared by the next retry. */
  message: null as string | null,
  /** The confirmation before unfinished setup is abandoned is open. */
  confirming: false,
  /** What the agents list says once setup was recovered. Cleared when the list is left. */
  note: null as string | null,
  /** An agent whose create and setup just finished: its detail says so once it has loaded. */
  created: null as string | null,
  /** Said once by the always-mounted status region. */
  announcement: "",
}));

// ---- What the session says ---------------------------------------------------------------------
const open = computed(() => creation.value.open);
const creating = computed(() => open.value && creation.value.busy && creation.value.phase === "creating");
/** The first run of setup, straight after the create. A retry keeps the notice below on screen instead. */
const settingUp = computed(() => open.value && creation.value.phase === "setup" && creation.value.busy && !store.value.retrying);
/** The agent exists and a setup step did not finish: the one state this notice is for. It stays while a retry runs. */
const setupFailed = computed(() => open.value && creation.value.phase === "setup" && creation.value.createdId !== null && (!creation.value.busy || store.value.retrying));
const name = computed(() => creationTitle(creation.value.values["config.identity"] as CreationIdentity | undefined));
const scope = computed(() => scene.activeContext.value.path);
/** Every setup step of this create, in order, with what the session knows about it. Labels carry names, never IDs. */
const steps = computed(() => {
  const state = creation.value, labels = new Map(scopeSetupPlan(scope.value).map(step => [step.id as string, step.label]));
  return [...state.completedSteps, ...state.pendingSteps].map(id => ({ id, label: labels.get(id) ?? "Finish another part of its setup", state: state.completedSteps.includes(id) ? "Done" : state.uncertainStep === id ? "Not confirmed" : "Not done" }));
});
/** Why the last step did not finish, and whether a retry can help. Changes with each retry, so it is a status, not part of the alert. */
const failure = computed(() => setupFailure(creation.value.lastOutcome));
const statusLine = computed(() => store.value.retrying ? "Retrying scope setup…" : store.value.message ?? failure.value?.message ?? "");
/** A step refused for lack of permission will be refused again: Retry stays possible but is no longer the suggested action. */
const retryCanHelp = computed(() => store.value.retrying || failure.value?.kind !== "not-permitted");
/** What the user is left with if setup is never finished. */
const effect = computed(() => unfinishedSetupEffect(scope.value, name.value, creation.value.pendingSteps, creation.value.uncertainStep));

// ---- The agents list follows what exists --------------------------------------------------------
/**
 * Read the agents list again so it shows the created agent as it now is. If that read fails, the
 * earlier list is kept with the row this repository knows, as P01 does after a create. Resolves
 * what the read found.
 */
async function showCreated(id: string): Promise<"listed" | "absent" | "unread"> {
  const previous = workspace.catalog.value, repository = scene.repository.value;
  await workspace.loadCatalog();
  if (scene.repository.value !== repository) return "listed";
  // A list that was read and does not have the agent means the agent is gone, not that the read failed.
  if (workspace.catalogState.value === "ready") return workspace.catalog.value?.agents.some(agent => agent.id === id) ? "listed" : "absent";
  const row = await repository.knownAgent(id).catch(() => null);
  if (row && previous && scene.repository.value === repository) {
    workspace.catalog.value = { ...previous, agents: [...previous.agents.filter(agent => agent.id !== id), row] };
    workspace.catalogState.value = "ready";
  }
  return "unread";
}
function say(text: string) { store.value.note = text;store.value.announcement = text; }

// ---- Retry: only the unfinished steps, never the create ----------------------------------------
function flow(): CreationFlow {
  const session = scene.creation.value, repository = scene.repository.value;
  return { session, repository, submit: () => scene.submitCreation(), knowledgeBases: true, current: () => scene.creation.value === session && scene.repository.value === repository };
}
async function retry() {
  const state = store.value;
  if (!setupFailed.value || state.retrying) return;
  const current = flow(), search = workspace.route.value.search, title = name.value;
  state.retrying = true;state.message = null;
  try {
    const result = await resumeCreationSetup(current);
    if (result.kind === "stale" || !current.current()) return;
    if (result.kind === "gone") {
      // Deleted since: nothing was sent and the session is closed. Say so once, on the list as it now is.
      say(`${title} no longer exists, so its scope setup was dropped.`);
      void workspace.loadCatalog();
      workspace.navigateTo(agentsPath + search);
      return;
    }
    if (result.kind !== "created") { state.message = result.kind === "setup" ? result.message : null;return; }
    const listed = await showCreated(result.id);
    if (!current.current()) return;
    current.session.cancel();
    if (listed === "absent") {
      say(`Scope setup was sent, but ${title} is no longer in the agents list.`);
      return;
    }
    store.value.created = result.id;
    workspace.navigateTo(agentPath(result.id, "config", search));
    if (listed === "unread") emit("listRefreshFailed", result.id);
  } catch {
    if (current.current()) state.message = creationMessages.setupCheckFailed;
  } finally { if (current.current()) state.retrying = false; }
}
/**
 * Abandon the unfinished setup, after its confirmation: the agent is kept as it is, creation closes
 * and with it the only way this app has to finish the setup. The list is read again.
 */
function abandon() {
  if (!setupFailed.value || store.value.retrying) return;
  const search = workspace.route.value.search, title = name.value, id = leaveCreationSetup(scene.creation.value);
  if (id === null) return;
  store.value.message = null;
  // Said once; the list itself shows the agent as it was left, and nothing more is added to that page.
  store.value.announcement = `Scope setup for ${title} was abandoned.`;
  void showCreated(id);
  workspace.navigateTo(agentsPath + search);
}
function askAbandon() { if (setupFailed.value && !store.value.retrying) store.value.confirming = true; }
function answered(event: CustomEvent<ConfirmationDialogActionDetail>) {
  store.value.confirming = false;
  if (event.detail.action === "confirm") abandon();
}
// ---- The notice takes focus on its action when it appears, and its actions stay in view as it grows ----
const retryButton = ref<HTMLButtonElement | null>(null);
defineExpose({ retrying: computed(() => store.value.retrying), retryButton });
if (props.region === "create-submit") {
  // The notice is under the header and its status and steps come after the actions, so the actions
  // do not move when the status changes and focus stays on Retry through a retry.
  watch(setupFailed, failed => { if (failed) void nextTick(() => retryButton.value?.focus()); }, { immediate: true, flush: "post" });
}
// ---- Shell work, done once by the always-mounted overlays region -------------------------------
if (props.region === "overlays") {
  // A create that finished (its own setup included) is said once on the agent's detail, where P01 opens it.
  watch(() => creation.value.phase === "done" ? creation.value.createdId : null, id => { if (id && !store.value.retrying) store.value.created = id; });
  watch([() => workspace.route.value.kind, () => workspace.route.value.agentId, () => workspace.detailState.value], ([kind, agent, state]) => {
    const id = store.value.created;
    if (!id || kind !== "detail" || agent !== id || state !== "ready") return;
    const here = creationScopeLabel(scope.value), text = here ? `Agent created. It’s available at ${here}.` : "Agent created.";
    store.value.created = null;store.value.announcement = text;workspace.savedNotice.value = text;
  });
  watch(() => workspace.route.value.kind, kind => {
    if (kind !== "list") store.value.note = null;
    if (kind !== "list" && kind !== "detail") store.value.created = null;
  });
  watch(() => props.dialogOpen, (visible, wasVisible) => {
    const { phase, createdId, busy } = creation.value;
    if (visible || !wasVisible || phase !== "setup" || !createdId || busy || workspace.route.value.kind !== "list") return;
    const session = scene.creation.value, title = name.value;
    void showCreated(createdId).then(found => {
      if (found === "absent" && scene.creation.value === session && !session.snapshot().busy && session.snapshot().phase === "setup" && leaveCreationSetup(session) !== null) {
        say(`${title} no longer exists, so its scope setup was dropped.`);
      }
    });
  });
  // The list's Available switch can finish the last step itself (below a product, the product's binding
  // already records the creation scope). When the row shows the agent as this scope's own and
  // available, with only that step open, the setup is finished: the session closes and the notice goes.
  watch(() => {
    const state = creation.value;
    if (!state.open || state.phase !== "setup" || state.busy || store.value.retrying || !state.createdId) return null;
    if (state.pendingSteps.length !== 1 || state.pendingSteps[0] !== "p07.enable-scope") return null;
    const row = workspace.catalog.value?.agents.find(agent => agent.id === state.createdId);
    return row?.available && row.editable ? state.createdId : null;
  }, id => {
    if (!id) return;
    const title = name.value, here = creationScopeLabel(scope.value);
    if (leaveCreationSetup(scene.creation.value) !== null) say(`Scope setup finished. ${title} is available at ${here}.`);
  });
  // Another workspace or scope has its own list: nothing said about this one carries over.
  watch(() => scene.repository.value, () => { store.value.note = null;store.value.created = null;store.value.announcement = "";store.value.message = null;store.value.confirming = false; });
  const stop = workspace.registerLeaveGuard({
    label: "the new agent’s scope setup",
    blocks: target => open.value && creation.value.phase === "setup" && !creation.value.busy && (target.kind === "leave" || target.kind === "navigate" && props.dialogOpen),
    mode: () => "uncertain",
    // The agent exists, so "may already have been created" would be untrue: the dialog says this instead.
    // Cancel, a scope change and sign-out all reach this guard as the same target, so one text is true for each of them.
    get leave() { return { title: "Leave before scope setup is finished?", advice: `${name.value} was created, but its scope setup isn’t finished. ${unfinishedSetupSummary(scope.value, name.value, creation.value.pendingSteps, creation.value.uncertainStep)} Stay to retry, or leave and finish it from the Agents list before you change workspace or reload.` }; },
    // The read that settles an unconfirmed step is part of the retry: nothing may leave until it is known.
    isBusy: () => store.value.retrying,
    // Reached only when other unsaved work is discarded in the same dialog: the setup is then given up too.
    discard: () => { const id = leaveCreationSetup(scene.creation.value);if (id !== null) { store.value.message = null;void showCreated(id); } },
  });
  onScopeDispose(stop);
}
</script>

<template>
  <template v-if="region === 'create-submit'">
    <AcornText v-if="creating" size="sm" role="status"><p>Creating the agent…</p></AcornText>
    <AcornText v-else-if="settingUp" size="sm" role="status"><p>Agent created. Finishing scope setup…</p></AcornText>
    <AcornStack v-else-if="setupFailed">
      <!-- The alert's sentence does not change between retries: what changes is said by the status line below. -->
      <AcornInlineAlert tone="warning" announcement="assertive">
        <div data-acorn-inline-alert-message><p>{{ name }} was created, but its scope setup isn’t finished.</p></div>
        <div data-acorn-inline-alert-actions>
          <AcornButton :variant="retryCanHelp ? 'primary' : 'secondary'" size="sm" :loading="store.retrying"><button ref="retryButton" type="button" aria-describedby="p07-setup-status p07-setup-steps" :aria-disabled="store.retrying" @click="retry">Retry scope setup</button></AcornButton>
          <AcornButton variant="ghost" size="sm"><button type="button" :disabled="store.retrying" @click="askAbandon">Abandon scope setup</button></AcornButton>
        </div>
      </AcornInlineAlert>
      <AcornText size="sm" role="status"><p id="p07-setup-status">{{ statusLine }}</p></AcornText>
      <AcornList><ul id="p07-setup-steps" aria-label="Scope setup steps"><li v-for="step in steps" :key="step.id"><AcornText size="sm"><span>{{ step.state }}: {{ step.label }}</span></AcornText></li></ul></AcornList>
      <AcornConfirmationDialog :open="store.confirming" :final-focus-element="retryButton" @confirmation-action="answered">
        <section data-acorn-confirmation-dialog-content class="agents-dialog">
          <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Abandon scope setup?</h2></AcornHeading></header>
          <div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>{{ effect }}</p></AcornText></AcornBox></div>
          <footer class="agents-dialog-actions">
            <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Keep setup</button></AcornButton>
            <!-- eslint-disable-next-line acorn/destructive-variant-matches-action -- Abandon irreversibly drops unfinished scope setup; the P07 scope-error browser check verifies the warning and destructive confirmation. -->
            <AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Abandon scope setup</button></AcornButton>
          </footer>
        </section>
      </AcornConfirmationDialog>
    </AcornStack>
  </template>
  <template v-else-if="region === 'list'">
    <AcornInlineAlert v-if="setupFailed" tone="warning" announcement="polite">
      <div data-acorn-inline-alert-message><p>{{ name }} was created, but its scope setup isn’t finished. Finish it before you change workspace or reload.</p></div>
      <div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('finishSetup')">Finish scope setup</button></AcornButton></div>
    </AcornInlineAlert>
    <AcornText v-else-if="store.note" size="sm" tone="secondary"><p>{{ store.note }}</p></AcornText>
  </template>
  <template v-else-if="region === 'overlays'">
    <AcornText size="sm" role="status"><span class="sr-only">{{ store.announcement }}</span></AcornText>
  </template>
  <slot v-else />
</template>

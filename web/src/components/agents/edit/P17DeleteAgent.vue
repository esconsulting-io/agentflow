<script setup lang="ts">
// Mounted once per region by AgentsWorkspace.vue. P17's own UI lives where the user acts:
//   - the "Delete agent" section at the end of a saved agent's Config page (edit/P17DeleteSection.vue,
//     placed by AgentConfigSection.vue), with its confirmation and whatever a delete left behind;
//   - one line above the Agents table after a delete (AgentsTable.vue reads `done` from ./P17Delete.ts).
// The `overlays` mount, which exists on every page of the workspace, keeps that state truthful as
// the user moves, and holds one leave guard. No other region renders anything of P17's.
import { nextTick, onScopeDispose, watch } from "vue";
import type { AgentSceneRegion } from "../scene-context";
import { useAgentScene } from "../scene-context";
import { closeConfirmation, dropAcceptedDeletes, settleUnconfirmedDeletes, useP17DeleteState } from "./P17Delete";
import { useP14Parents } from "./P14Parents";

const props = defineProps<{ region: AgentSceneRegion }>();

if (props.region === "overlays") {
  const scene = useAgentScene(), workspace = scene.workspace, state = useP17DeleteState(), parents = useP14Parents();
  /** The open agent, while its delete is unconfirmed: it may no longer exist. */
  const unconfirmed = () => { const agent = workspace.selected.value;return agent && state.value.notices[agent.id]?.kind === "unconfirmed" ? agent : null; };
  // A draft of an agent that may already be deleted cannot be saved until that is checked, so leaving
  // with one offers Discard or Keep editing and says why, not "Save changes". Cancel is not held.
  onScopeDispose(workspace.registerLeaveGuard({
    label: "the delete",
    blocks: target => target.kind !== "done" && workspace.dirty.value && unconfirmed() !== null,
    isBusy: () => state.value.pending !== null,
    discard: () => {},
    get advice() { const agent = unconfirmed();return agent ? `${agent.name} may have been deleted, so these changes can’t be saved until that is checked. Discard them or keep editing.` : undefined; },
  }));
  // A confirmation belongs to the agent it was opened on. Leaving that agent any way (browser Back
  // included) closes it, so it neither blocks Delete agent elsewhere nor reopens by itself later.
  watch(() => workspace.route.value.agentId, () => closeConfirmation(state.value));
  // A refusal, or a check that found the agent still listed, belongs to the visit it happened in.
  // An unconfirmed delete stays until a read settles it.
  watch(() => workspace.route.value.agentId, (_now, before) => {
    const notices = state.value.notices;
    if (before && notices[before] && notices[before].kind !== "unconfirmed") delete notices[before];
  });
  // "<name> was deleted." is said on the agents list the delete returned to, until that list is left or read again.
  watch([() => workspace.route.value.kind, workspace.catalogState], ([kind, catalog]) => { if (kind !== "list" || catalog !== "ready") state.value.done = null; });
  // The list must not go on showing an agent whose delete was accepted and never confirmed: arriving there reads what happened.
  // A delete whose request has not answered stays unconfirmed, and is read again when it answers (./P17Delete.ts).
  // An agent Core said it deleted is not shown again once its page is left, even if no list read has succeeded since:
  // it leaves the catalog first (no request), and then the lists are read.
  watch(() => workspace.route.value.kind === "list" && workspace.catalogState.value === "ready", listed => { if (listed) { dropAcceptedDeletes(scene, state.value, parents.stateFor);void settleUnconfirmedDeletes(scene, state.value, parents.stateFor); } });
  watch(() => workspace.route.value.agentId, async id => {
    await nextTick();
    if (workspace.route.value.agentId === id && workspace.catalogState.value === "ready") {
      dropAcceptedDeletes(scene, state.value, parents.stateFor);
    }
  });
}
</script>

<template>
  <slot />
</template>

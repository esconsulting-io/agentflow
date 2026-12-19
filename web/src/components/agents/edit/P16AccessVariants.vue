<script setup lang="ts">
// P16 · Permission, scope and feature variants. Owner: the P16 scene session (docs/workflows/scenes/README.md).
// Mounted once per region by AgentsWorkspace.vue. The variant itself is derived in one place,
// src/lib/agents/access.ts, and reaches every scene through the catalog read; this component only
// says what that leaves the user with:
//   detail-notices  why the open agent cannot be changed here (one reason, in words);
//   overlays        mounted on every page: keeps the sections that are turned off out of the navigation,
//                   and takes an address that names one (typed, bookmarked or reached with Back) to Config.
// The list's line for a user with view access is the catalog's description (AgentsTable.vue).
import { computed, reactive, watch } from "vue";
import { AcornBadge } from "@esconsulting-io/acorn-ui-vue";
import { AcornText } from "../../AcornTypography";
import { agentSections } from "../../../lib/agents";
import { accessOf, hiddenSections, isReadOnlySystemAgent, readOnlyReason, systemEditLocked } from "../../../lib/agents/access";
import type { AgentSceneRegion } from "../scene-context";
import { useAgentScene } from "../scene-context";
import { useSectionHidden } from "./P16Access";

const props = defineProps<{ region: AgentSceneRegion | "detail-identity" }>();
const scene = useAgentScene(), workspace = scene.workspace;
const access = computed(() => accessOf(scene.repository.value));
const reason = computed(() => workspace.selected.value ? readOnlyReason(workspace.selected.value, { scope: scene.scope.value, access: access.value }) : null);
const managedSystemAgent = computed(() => workspace.selected.value && isReadOnlySystemAgent(workspace.selected.value));
const hasLockedEditAction = computed(() => systemEditLocked(workspace.selected.value, access.value, scene.repository.value.mode));
const sectionHidden = useSectionHidden();
/** The section whose address was just taken to Config, so the page can say why it is not where the address pointed. */
const redirected = scene.state("p16.redirected", () => reactive({ from: null as string | null }));
const sectionLabel = computed(() => agentSections.find(item => item.id === workspace.route.value.section)?.label ?? "");

if (props.region === "overlays") {
  // The shell resets its layout when the scope changes (a new repository), so the sections are set again for each.
  watch(() => scene.repository.value, () => {
    // Added to what is there, never replacing it: the shell's defaults are empty, and another scene may hide a section of its own.
    const hidden = hiddenSections(access.value), layout = scene.layout;
    if (!hidden.length) return;
    layout.detail.hiddenSections = [...new Set([...layout.detail.hiddenSections, ...hidden])];
  }, { immediate: true, flush: "post" });
  // The address of a section that is turned off replaces itself with Config, so Back never returns to it, and says why.
  watch(sectionHidden, hidden => {
    if (!hidden) return;
    const label = sectionLabel.value;
    workspace.navigateTo(workspace.sectionPath("config"), true, true);
    redirected.value.from = label;
  }, { immediate: true, flush: "post" });
  // The line is about arriving: it goes when the user moves to another section or agent.
  watch([() => workspace.route.value.section, () => workspace.route.value.agentId], ([section]) => { if (section !== "config") redirected.value.from = null; });
}
</script>

<template>
  <AcornBadge v-if="props.region === 'detail-identity' && managedSystemAgent && !hasLockedEditAction" size="sm" data-p16-access>Read only · Managed by AgentFlow</AcornBadge>
  <template v-else-if="props.region === 'detail-notices'">
    <AcornText v-if="reason && !managedSystemAgent" size="sm"><p data-p16-access>{{ reason }}</p></AcornText>
    <AcornText v-if="redirected.from && workspace.route.value.section === 'config'" size="sm" role="status"><p>{{ redirected.from }} is turned off for this workspace. Showing Config.</p></AcornText>
  </template>
</template>

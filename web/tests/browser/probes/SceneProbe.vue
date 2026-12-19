<script setup lang="ts">
// TEST ONLY. Served by the local browser-test server in place of
// src/components/agents/SceneProbe.vue. Renders nothing unless a test enabled the probe.
import { onScopeDispose, ref } from "vue";
import { AcornBox, AcornButton, AcornInformationList } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../../src/components/AcornTypography";
import { useAgentScene } from "../../../src/components/agents/scene-context";
import type { AgentSceneRegion } from "../../../src/components/agents/scene-context";
import { agentCreatePath } from "../../../src/lib/agents";
import { probeEnabled } from "./probe-scenes";

defineProps<{ region: AgentSceneRegion }>();
const scene = useAgentScene();
const immediate = String((globalThis as { __agentSceneProbe?: boolean | string }).__agentSceneProbe).split(",").includes("immediate");
// Option "hide-detail" (P16): leave a section out of a saved agent's navigation through `layout.detail.hiddenSections`.
if (String((globalThis as { __agentSceneProbe?: boolean | string }).__agentSceneProbe).split(",").includes("hide-detail")) scene.layout.detail.hiddenSections = ["knowledge-bases"];
// Option "guard": a leave guard without `save` that gives its own `advice` and counts its `discard()` calls,
// armed by a button, to prove the leave dialog uses the advice and still discards the guard's work.
const flag = (globalThis as { __agentSceneProbe?: boolean | string }).__agentSceneProbe;
const guardOption = typeof flag === "string" && flag.split(",").includes("guard");
const guardArmed = ref(false);
if (guardOption) onScopeDispose(scene.workspace.registerLeaveGuard({
  label: "probe work", advice: "Probe work is kept only on this page, so it can’t be saved from here. Discard or keep editing.",
  blocks: target => guardArmed.value && target.kind !== "done",
  discard() { guardArmed.value = false;const counter = globalThis as { __probeGuardDiscards?: number };counter.__probeGuardDiscards = (counter.__probeGuardDiscards ?? 0) + 1; },
}));
// Option "leave-guard": a guard in "uncertain" mode that gives its own `leave` title and sentence, to
// prove the leave form of the dialog uses them, keeps the work and never calls discard().
const leaveOption = typeof flag === "string" && flag.split(",").includes("leave-guard");
if (leaveOption) onScopeDispose(scene.workspace.registerLeaveGuard({
  label: "probe setup", mode: () => "uncertain", leave: { title: "Leave probe setup unfinished?", advice: "Probe setup exists but isn’t finished. Leave it unfinished, or stay." },
  blocks: target => guardArmed.value && target.kind !== "done",
  discard() { const counter = globalThis as { __probeGuardDiscards?: number };counter.__probeGuardDiscards = (counter.__probeGuardDiscards ?? 0) + 1; },
}));
const transition = flag === "transition";
function openDetails(event: MouseEvent, alternate = false) {
  scene.companion.open({ owner: "PROBE", label: "Probe details", dismissLabel: "Close probe details", subject: alternate, returnFocus: event.currentTarget as HTMLElement });
}
</script>

<template>
  <template v-if="probeEnabled">
    <AcornButton v-if="region === 'list-header'" variant="primary" size="sm"><a :href="agentCreatePath()" @click="scene.workspace.navigate($event, agentCreatePath())">Create agent</a></AcornButton>
    <!-- Mode "immediate": stands in for controls that save at once (parent agents, assignments). Each press reports one immediate save. -->
    <template v-else-if="region === 'detail-header' && immediate">
      <AcornButton variant="secondary" size="sm"><button type="button" @click="scene.noteImmediateSave('Probe links')">Save a probe link now</button></AcornButton>
      <AcornButton variant="secondary" size="sm"><button type="button" @click="scene.noteImmediateSave('Probe tags')">Save a probe tag now</button></AcornButton>
    </template>
    <template v-else-if="region === 'detail-header'">
      <AcornButton variant="secondary" size="sm"><button type="button" @click="openDetails">Open probe details</button></AcornButton>
      <AcornButton v-if="transition" variant="secondary" size="sm"><button type="button" @click="openDetails($event, true)">Open alternate probe details</button></AcornButton>
      <AcornButton v-if="guardOption || leaveOption" variant="secondary" size="sm"><button type="button" @click="guardArmed = true">Arm probe guard</button></AcornButton>
    </template>
    <template v-else-if="region === 'companion-panel' && scene.companion.current.value?.owner === 'PROBE'">
      <AcornHeading size="sm" slot="header"><h2>{{ scene.companion.current.value?.subject ? "Alternate probe heading" : "Probe heading" }}</h2></AcornHeading>
      <AcornBox><AcornText size="sm"><p>{{ transition ? "Probe body. ".repeat(700) : "Probe body" }}</p></AcornText>
        <AcornInformationList v-if="transition"><dl><div><dt>Availability</dt><dd>Available</dd></div></dl></AcornInformationList>
        <!-- The seam for a Panel whose opener may be gone: close with a fallback focus target (the page heading). -->
        <AcornButton variant="secondary" size="sm"><button type="button" @click="scene.companion.close({ fallback: scene.workspace.pageHeading.value })">Close with fallback</button></AcornButton>
        <AcornButton variant="secondary" size="sm"><button type="button" @click="scene.companion.current.value?.returnFocus?.remove();scene.companion.close({ fallback: scene.workspace.pageHeading.value })">Remove opener and close</button></AcornButton>
      </AcornBox>
    </template>
  </template>
</template>

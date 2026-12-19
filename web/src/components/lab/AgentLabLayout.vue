<script setup lang="ts">
import { computed } from "vue";
import { agentLabBreadcrumbHeader, agentLabShell, type AgentLabPage, type AgentLabPageId } from "../../lib/workspace-navigation";
import WorkspaceSectionLayout from "../WorkspaceSectionLayout.vue";
import "./lab.css";

const props = defineProps<{ activePage: AgentLabPageId; link: (path: string) => string; menuOpen: boolean;
  recordHeader?: { title: string; parentLabel: string; parentPath: string; headingId: string; titleInPage?: boolean; actionsInHeader?: boolean } | null }>();
const emit = defineEmits<{ navigate: [event: MouseEvent, path: string]; "open-navigation": [button: HTMLButtonElement];
  "record-parent": [event: MouseEvent] }>();
const active = computed<AgentLabPage>(() => agentLabShell.pages.find(page => page.id === props.activePage)!);
const view = computed(() => ({ label: props.recordHeader?.title ?? active.value.surfaceLabel ?? active.value.label, icon: active.value.icon }));
const breadcrumbParent = computed(() => {
  const treatment = active.value.viewHeader;
  if (treatment?.kind === agentLabBreadcrumbHeader) {
    return agentLabShell.pages.find(page => page.id === treatment.parent);
  }
});
const breadcrumb = computed(() => {
  const record = props.recordHeader;
  if (record) return { label: record.parentLabel, href: props.link(record.parentPath), titleInPage: record.titleInPage };
  const parent = breadcrumbParent.value;
  return parent ? { label: parent.label, href: props.link(parent.path) } : undefined;
});

function navigateParent(event: MouseEvent) {
  if (props.recordHeader) emit("record-parent", event);
  else if (breadcrumbParent.value) emit("navigate", event, breadcrumbParent.value.path);
}
</script>

<template>
  <WorkspaceSectionLayout class="lab-page-work" :shell="agentLabShell" :view="view" :active-page="activePage"
    :link="link" :navigation-label="`${agentLabShell.label} pages`" :breadcrumb="breadcrumb"
    :heading-id="recordHeader?.titleInPage ? undefined : recordHeader?.headingId" :menu-open="menuOpen"
    @navigate="(event, path) => $emit('navigate', event, path)"
    @navigate-parent="navigateParent" @open-navigation="$emit('open-navigation', $event)">
    <template v-if="recordHeader && (!recordHeader.titleInPage || recordHeader.actionsInHeader)" #view-actions><slot name="record-actions" /></template>
    <template #main-content><slot /></template>
  </WorkspaceSectionLayout>
</template>

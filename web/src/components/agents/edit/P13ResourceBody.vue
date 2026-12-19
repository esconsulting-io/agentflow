<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef } from "vue";
import { AcornContentSection, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import ItemDetailInformation from "../../item-detail/ItemDetailInformation.vue";
import ArtifactTypeDetails from "../../artifacts/ArtifactTypeDetails.vue";
import GuardrailDetailsPanel from "../../guardrails/GuardrailDetailsPanel.vue";
import KnowledgeBaseDetailsDrawer from "../../knowledge-bases/KnowledgeBaseDetailsDrawer.vue";
import SkillDetailsPanel from "../../skills/SkillDetailsPanel.vue";
import ToolDetailsDrawer from "../../tools/ToolDetailsDrawer.vue";
import type { KnowledgeBaseDetailTab } from "../../../lib/knowledge-bases";
import type { SkillsCompanionView } from "../../../lib/skills";
import type { ResourceSection } from "../../../lib/agents";
import { resourceNouns, resourceTitle } from "../../../lib/agents/resource-details";
import type { ResourceDetailView } from "../../../lib/agents/resource-details";
import { useAgentScene } from "../scene-context";
import P13Facts from "./P13Facts.vue";
import P13ResourceStatus from "./P13ResourceStatus.vue";
import { resourceDetailsDrawerId } from "./P13Open";

const props = defineProps<{ section: ResourceSection; resourceId: string; name: string; returnFocus?: HTMLElement | null }>();
const emit = defineEmits<{ close: [] }>();
const scene = useAgentScene();
const noun = computed(() => resourceNouns[props.section]);
// Once the record is read its own name is the title: the list may not have had it (a knowledge base beyond the list's first page).
const title = computed(() => state.value.status === "ready" ? state.value.view.name || resourceTitle(props.section, props.resourceId, props.name) : resourceTitle(props.section, props.resourceId, props.name));

type State = { status: "loading" } | { status: "error" } | { status: "missing" } | { status: "ready"; view: ResourceDetailView };
const state = shallowRef<State>({ status: "loading" }), retrying = ref(false);
let request: AbortController | null = null;

/** What the resource list already knows, for a workspace with no detail reads (preview data). */
function listed(): State {
  const row = scene.workspace.resources.value?.[props.section].find(item => item.id === props.resourceId);
  if (!row) return { status: "missing" };
  const facts = [{ term: "Resource type", value: noun.value[0].toUpperCase() + noun.value.slice(1) }, { term: "Availability", value: row.available ? "Available" : "Unavailable for new assignments", tone: row.available ? "success" as const : "warning" as const }];
  const base = { name: row.name, description: row.description, facts };
  if (props.section === "skills") return { status: "ready", view: { ...base, kind: "skills" } };
  if (props.section === "artifacts") return { status: "ready", view: { ...base, kind: "artifacts" } };
  if (props.section === "tools") return { status: "ready", view: { ...base, kind: "tools", available: row.available } };
  if (props.section === "guardrails") return { status: "ready", view: { ...base, kind: "guardrails" } };
  return { status: "ready", view: { ...base, kind: "knowledge-bases", files: { facts: [], sources: [] }, content: { facts: [] }, search: { facts: [] } } };
}
async function load(retry = false) {
  // One read at a time: a second Retry while one is pending does nothing.
  if (retry && retrying.value) return;
  if (scene.repository.value.mode !== "live") { state.value = listed();return; }
  const current = request = new AbortController();
  // A retry keeps the error and its action in place, with the action busy, until the answer is known.
  if (retry) retrying.value = true;else state.value = { status: "loading" };
  let next: State;
  try { const view = await scene.repository.value.resourceDetail(props.section, props.resourceId, current.signal);next = view ? { status: "ready", view } : { status: "missing" }; }
  catch { next = { status: "error" }; }
  // Closed or replaced since: this answer belongs to nothing on screen.
  if (request !== current) return;
  request = null;
  const drawer = document.getElementById(resourceDetailsDrawerId);
  const focusLeaves = retry && next.status !== "error" && drawer?.contains(document.activeElement) &&
    Boolean(document.activeElement?.closest("acorn-inline-alert"));
  state.value = next;retrying.value = false;
  if (focusLeaves) {
    await nextTick();
    drawer?.querySelector<HTMLElement>("[data-acorn-drawer-title]")?.focus({ preventScroll: true });
  }
}
onBeforeUnmount(() => { request?.abort();request = null; });
void load();

const view = computed(() => state.value.status === "ready" ? state.value.view : null);
const knowledgeTab = ref<KnowledgeBaseDetailTab | "search">("overview");
const knowledgeExtraTabs = [{ id: "search", label: "Search preview" }] as const;
const skill = computed<SkillsCompanionView>(() => {
  const record = view.value?.kind === "skills" ? view.value.record ?? null : null;
  const repository = scene.repository.value;
  return {
    id: props.resourceId,
    title: title.value,
    contextKey: props.resourceId,
    state: record ? "ready" : state.value.status === "loading" ? "loading" : "error",
    detail: record,
    readFile: (path, signal) => repository.skillFile(props.resourceId, path, signal),
  };
});
const artifact = computed(() => ({
  type: view.value?.kind === "artifacts" ? view.value.record ?? null : null,
  title: title.value,
  state: state.value.status === "missing" ? "error" as const : state.value.status,
}));
const guardrail = computed(() => view.value?.kind === "guardrails" ? view.value.record ?? null : null);
const knowledge = computed(() => view.value?.kind === "knowledge-bases" && view.value.record ? view.value : null);
const tool = computed(() => view.value?.kind === "tools" ? view.value : null);
const toolDetail = computed(() => tool.value ? {
  description: tool.value.description,
  source: tool.value.source,
  group: tool.value.group,
  schema: tool.value.schema,
  availability: tool.value.available === false
    ? { label: "Unavailable for new assignments", tone: "warning" as const }
    : { label: "Available", tone: "success" as const },
} : undefined);
const feedback = computed(() => ({ status: state.value.status, noun: noun.value, title: title.value, view: view.value, retrying: retrying.value }));
const assignment = computed(() => ({ drawerId: resourceDetailsDrawerId, returnFocus: props.returnFocus }));
const drawerLabels = computed(() => ({ label: `${title.value} details`, dismissLabel: "Close resource details" }));
</script>

<template>
  <SkillDetailsPanel v-if="section === 'skills'" :view="skill" :assignment="assignment" @close="emit('close')">
    <template #fallback><P13ResourceStatus v-bind="feedback" @retry="load(true)" /></template>
  </SkillDetailsPanel>
  <ArtifactTypeDetails v-else-if="section === 'artifacts'" :view="artifact" :assignment="assignment" @close="emit('close')">
    <template #fallback><P13ResourceStatus v-bind="feedback" @retry="load(true)" /></template>
    <template v-if="artifact.type" #context-details>
      <ItemDetailInformation :rows="[{ key: 'review', label: 'Review', value: artifact.type.requires_review ? 'Required before use' : 'Not required' }]" stacked />
    </template>
  </ArtifactTypeDetails>
  <GuardrailDetailsPanel v-else-if="section === 'guardrails'" :record="guardrail" :title="title" :assignment="assignment" @close="emit('close')">
    <template #fallback><P13ResourceStatus v-bind="feedback" @retry="load(true)" /></template>
  </GuardrailDetailsPanel>
  <ToolDetailsDrawer v-else-if="section === 'tools'" :title="title" :tool-id="resourceId" :detail="toolDetail" :identity="tool?.identity"
    :id="resourceDetailsDrawerId" :return-focus="returnFocus" v-bind="drawerLabels" @close="emit('close')">
    <template #fallback><P13ResourceStatus v-bind="feedback" @retry="load(true)" /></template>
    <template v-if="tool?.approval != null" #context-details>
      <div><dt>Approval</dt><dd>{{ tool.approval ? 'Required before each use' : 'Not required' }}</dd></div>
    </template>
  </ToolDetailsDrawer>
  <KnowledgeBaseDetailsDrawer v-else :title="title" :record="knowledge?.record" :tab="knowledgeTab" :extra-tabs="knowledgeExtraTabs"
    :show-tabs="Boolean(knowledge)" :id="resourceDetailsDrawerId" :return-focus="returnFocus" v-bind="drawerLabels"
    @tab="knowledgeTab = $event" @close="emit('close')">
    <template #fallback><P13ResourceStatus v-bind="feedback" @retry="load(true)" /></template>
    <template v-if="knowledge" #availability><P13Facts label="Availability" :facts="knowledge.facts.filter(fact => fact.term !== 'Group')" /></template>
    <template v-if="knowledge" #tab-content="{ tab }">
      <template v-if="tab === 'files'">
        <P13Facts label="Files" :facts="knowledge.files.facts" />
        <AcornContentSection v-if="knowledge.files.sources.length">
          <AcornHeading size="md" slot="heading"><h3 id="p13-sources-heading">Sources</h3></AcornHeading>
          <AcornStack role="list" aria-labelledby="p13-sources-heading">
            <AcornText v-for="source in knowledge.files.sources" :key="source" size="md" role="listitem"><span>{{ source }}</span></AcornText>
          </AcornStack>
        </AcornContentSection>
      </template>
      <P13Facts v-else-if="tab === 'content'" label="Content" :facts="knowledge.content.facts" />
      <template v-else-if="tab === 'search'">
        <P13Facts v-if="knowledge.search.facts.length" label="Search settings" :facts="knowledge.search.facts" />
        <AcornText v-else size="md" tone="secondary"><p>No search settings are recorded for this knowledge base.</p></AcornText>
      </template>
    </template>
  </KnowledgeBaseDetailsDrawer>
</template>

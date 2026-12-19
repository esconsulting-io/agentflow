<script setup lang="ts">
import { tableColumns, vResponsiveColumns } from '../tables/responsive-columns';
import { vDrawerScrollFade } from "../../composables/drawer-scroll-fade";
import DrawerRegion from "../DrawerRegion.vue";
import { computed, nextTick, ref, shallowRef, watch } from "vue";
import { AcornBox, AcornButton, AcornCheckbox, AcornDisclosure, AcornFormField,
  AcornHeading, AcornInformationList, AcornInput, AcornSearchInput, AcornSelect, AcornStack, AcornTable, AcornTabs } from "@esconsulting-io/acorn-ui-vue";
import { AcornText } from "../AcornTypography";
import AppIcon from "../AppIcon.vue";
import CollectionDetailDrawer from "../CollectionDetailDrawer.vue";
import LoadingStatus from "../LoadingStatus.vue";
import SkillDetailsPanel from "../skills/SkillDetailsPanel.vue";
import { advancedRows, comparedRuntime, instructionSections, resourceDifference, runtimeDisplay, runtimeRows } from "../../lib/experiment-settings";
import type { ComparedRun } from "../../lib/experiment-settings";
import { experimentResourceKinds } from "../../lib/experiments";
import type { ExperimentCandidateDetails, ExperimentResource, ExperimentResourceKind, ExperimentsRepository } from "../../lib/experiments";
import type { SkillsCompanionView } from "../../lib/skills";
import type { SkillsRepository } from "../../lib/skills-repository";

const props = defineProps<{
  experimentId: string; runs: ComparedRun[]; repository: ExperimentsRepository;
  skillsRepository?: SkillsRepository; returnFocus: HTMLElement | null;
}>();
defineEmits<{ close: [] }>();
type Tab = "overview" | ExperimentResourceKind | "instructions";
const tabs = [{ id: "overview", label: "Overview" }, ...experimentResourceKinds, { id: "instructions", label: "Instructions" }] as const;
const tab = ref<Tab>("overview");
const tabList = ref<HTMLElement | null>(null);
const heading = ref<HTMLElement | null>(null);
const detailHeading = ref<HTMLElement | null>(null);
const loading = ref(true);
const loaded = ref(false);
const revision = ref(0);
const records = shallowRef(new Map<string, ExperimentCandidateDetails>());
const filters = ref(Object.fromEntries(experimentResourceKinds.map(({ id }) =>
  [id, { query: "", pair: "", differences: true }])) as Record<ExperimentResourceKind, { query: string; pair: string; differences: boolean }>);
const section = ref<string | null>(null);
const detail = shallowRef<{ kind: ExperimentResourceKind; resource: ExperimentResource; opener: HTMLElement } | null>(null);
const skill = shallowRef<SkillsCompanionView | null>(null);
const skillRevision = ref(0);
const runKey = computed(() => JSON.stringify(props.runs.map(run => [run.id, run.available, "agentId" in run ? run.agentId : run.name])));
const pinned = computed(() => props.runs[0]);

watch([() => props.experimentId, () => props.repository, runKey, revision], async (_, __, cleanup) => {
  const controller = new AbortController();
  cleanup(() => controller.abort());
  loading.value = true;
  records.value = new Map();
  const { getCandidateDetails, executionUnavailable } = props.repository;
  const results = getCandidateDetails && !executionUnavailable
    ? await Promise.allSettled(props.runs.filter(run => run.available).map(async run =>
        [run.id, await getCandidateDetails(props.experimentId, run.id, controller.signal)] as const))
    : [];
  if (controller.signal.aborted) return;
  records.value = new Map(results.flatMap(result => result.status === "fulfilled" ? [result.value] : []));
  loading.value = false;
  loaded.value = true;
}, { immediate: true });

const unavailable = computed(() => props.runs.some(run => {
  const record = records.value.get(run.id);
  return !record || !record.runtime || record.instructions === null ||
    experimentResourceKinds.some(({ id }) => record.resources[id] === undefined);
}));
const assignments = (run: ComparedRun | undefined, kind: ExperimentResourceKind) => run && records.value.get(run.id)?.resources[kind];
const countDifferences = (run: ComparedRun, kind: ExperimentResourceKind) => resourceDifference(assignments(run, kind), assignments(pinned.value, kind));
const runtime = computed(() => new Map(props.runs.map(run => [run.id, comparedRuntime(run, records.value.get(run.id)?.runtime)])));
const valueFor = (run: ComparedRun, row: typeof runtimeRows[number] | typeof advancedRows[number]) =>
  runtimeDisplay(runtime.value.get(run.id) ?? {}, row.wire);
const runLabel = (run: ComparedRun) => run.id === pinned.value?.id ? "Pinned" : `Run ${props.runs.findIndex(item => item.id === run.id) + 1}`;
const columnNames = computed(() => new Map(props.runs.map((run, index) => {
  const repeated = props.runs.some(other => other.id !== run.id && other.name === run.name);
  return [run.id, repeated ? `${run.name} · Run ${index + 1}` : run.name];
})));

function matrix(kind: ExperimentResourceKind) {
  const { query, pair, differences } = filters.value[kind];
  const runs = props.runs.filter((run, index) => !pair || index === 0 || pair === run.id);
  const memberships = runs.map(run => {
    const list = assignments(run, kind);
    return list && new Set(list.map(item => item.id));
  });
  const comparable = runs.length > 1 && memberships.every(set => set !== undefined);
  const resources = new Map<string, ExperimentResource>();
  for (const run of runs) for (const resource of assignments(run, kind) ?? []) {
    if (!resources.has(resource.id)) resources.set(resource.id, resource);
  }
  const rows = [...resources.values()]
    .filter(resource => resource.name.toLocaleLowerCase().includes(query.trim().toLocaleLowerCase()))
    .map(resource => ({ resource, status: memberships.map(set => set?.has(resource.id)) }))
    .filter(row => !differences || !comparable || row.status.some(present => present !== row.status[0]))
    .sort((left, right) => left.resource.name.localeCompare(right.resource.name));
  return { runs, rows, comparable };
}
const matrices = computed(() => Object.fromEntries(experimentResourceKinds.map(({ id }) => [id, matrix(id)])) as
  Record<ExperimentResourceKind, ReturnType<typeof matrix>>);

async function resourceTab(kind: ExperimentResourceKind, pair = "") {
  filters.value[kind] = { query: "", pair, differences: true };
  tab.value = kind;
  await nextTick();
  tabList.value?.querySelector<HTMLElement>(`[data-acorn-tabs-tab="${kind}"]`)?.focus();
}

const instructionRuns = computed(() => props.runs.map(run => {
  const text = records.value.get(run.id)?.instructions ?? null;
  return { run, text, sections: text ? instructionSections(text) : new Map<string, { label: string; text: string }>() };
}));
const sections = computed(() => new Map(instructionRuns.value.flatMap(({ sections }) => [...sections].map(([key, value]) => [key, value.label] as const))));
const fullText = "full";
const selectedSection = computed(() => section.value === fullText || (section.value && sections.value.has(section.value))
  ? section.value : sections.value.keys().next().value ?? fullText);
const instructionText = (run: typeof instructionRuns.value[number]) => selectedSection.value === fullText
  ? run.text : run.sections.get(selectedSection.value)?.text;

watch([detail, () => props.skillsRepository, skillRevision], async ([selected, repository], _, cleanup) => {
  skill.value = null;
  if (selected?.kind !== "skills" || !repository) return;
  const { id, name } = selected.resource;
  const controller = new AbortController();
  cleanup(() => controller.abort());
  const view: SkillsCompanionView = {
    id, title: name, contextKey: repository.key, state: "loading", detail: null,
    readFile: (path, signal) => repository.content(id, path, signal),
  };
  skill.value = view;
  try {
    const record = await repository.retrieve(id, controller.signal);
    if (!controller.signal.aborted) skill.value = { ...view, state: "ready", detail: record };
  } catch {
    if (!controller.signal.aborted) skill.value = { ...view, state: "error" };
  }
});
const detailType = computed(() => experimentResourceKinds.find(item => item.id === detail.value?.kind)?.label);
const assignedRuns = computed(() => {
  const selected = detail.value;
  return selected ? props.runs.filter(run => assignments(run, selected.kind)?.some(resource => resource.id === selected.resource.id)) : [];
});

async function closeDetail() {
  const opener = detail.value?.opener;
  detail.value = null;
  await nextTick();
  requestAnimationFrame(() => {
    if (!detail.value && opener?.isConnected && !opener.closest("[inert]")) opener.focus({ preventScroll: true });
  });
}
</script>

<template>
  <CollectionDetailDrawer label="Compare settings" dismiss-label="Close Compare settings" size="lg"
    :body-scroll="tab === 'overview' ? 'drawer' : 'content'"
    :initial-focus="heading" :return-focus="returnFocus" @close="$emit('close')">
    <template #heading><AcornHeading size="sm"><h2 ref="heading" data-acorn-drawer-title tabindex="-1">Compare settings</h2></AcornHeading></template>
    <DrawerRegion v-if="!loaded"><LoadingStatus message="Loading run settings…" /></DrawerRegion>
        <AcornTabs v-else v-drawer-scroll-fade :value="tab" class="experiment-settings-tabs"
          :class="{ 'experiment-settings-comparisons': tab !== 'overview' }" controlled label="Settings comparison"
          @tabs-change-request="tab = ($event.detail.value ?? 'overview') as Tab">
          <div ref="tabList" data-acorn-tabs-list="underline">
            <button v-for="item in tabs" :key="item.id" type="button" :data-acorn-tabs-tab="item.id">{{ item.label }}</button>
          </div>
          <div data-acorn-tabs-panels>
            <section data-acorn-tabs-panel="overview">
              <DrawerRegion><AcornStack gap="--acorn-space-sm">
        <slot name="run-management" />
        <AcornText v-if="repository.mode === 'live'" tone="secondary" size="sm"><p>Run overrides and current agent settings</p></AcornText>
        <LoadingStatus v-if="loading" message="Loading run settings…" />
        <div v-else-if="unavailable" class="experiment-settings-filters">
          <AcornText tone="secondary" size="sm" role="status"><p>{{ repository.executionUnavailable || 'Some settings are unavailable.' }}</p></AcornText>
          <AcornButton v-if="!repository.executionUnavailable && runs.some(run => run.available)" size="sm" variant="secondary">
            <button type="button" @click="revision++">Reload settings</button>
          </AcornButton>
        </div>
                <AcornTable class="experiment-settings-scroll" row-dividers="all"><table v-responsive-columns="tableColumns.settingsRuns" class="experiment-settings-table" aria-label="Run settings overview">
                  <thead><tr><th scope="col">Settings</th><th v-for="run in runs" :key="run.id" scope="col">{{ columnNames.get(run.id) }}</th></tr></thead>
                  <tbody>
                    <tr v-for="row in runtimeRows" :key="row.wire">
                      <th scope="row">{{ row.label }}</th><td v-for="run in runs" :key="run.id">{{ valueFor(run, row) }}</td>
                    </tr>
                    <tr v-for="kind in experimentResourceKinds" :key="kind.id">
                      <th scope="row"><AcornButton class="experiment-settings-action" variant="link" size="sm"><button type="button" @click="resourceTab(kind.id)">{{ kind.label }}</button></AcornButton></th>
                      <td v-for="run in runs" :key="run.id">
                        <AcornText v-if="assignments(run, kind.id)" size="sm"><span data-acorn-table-numeric>{{ assignments(run, kind.id)?.length }} assigned</span></AcornText>
                        <AcornText v-else tone="secondary" size="sm"><span>Unavailable</span></AcornText>
                        <AcornButton v-if="run.id !== pinned?.id && countDifferences(run, kind.id)" class="experiment-settings-action" variant="link" size="xs">
                          <button type="button" :aria-label="`${countDifferences(run, kind.id)} differences in ${kind.label} for ${runLabel(run)}`" @click="resourceTab(kind.id, run.id)">
                            {{ countDifferences(run, kind.id) }} {{ countDifferences(run, kind.id) === 1 ? 'difference' : 'differences' }}
                          </button>
                        </AcornButton>
                        <AcornText v-else-if="run.id !== pinned?.id && countDifferences(run, kind.id) === 0" tone="secondary" size="sm"><span>0 differences</span></AcornText>
                      </td>
                    </tr>
                  </tbody>
                </table></AcornTable>
                <AcornDisclosure label="Advanced" size="sm" content-alignment="edge">
                  <AcornTable class="experiment-settings-scroll" row-dividers="all"><table v-responsive-columns="tableColumns.settingsRuns" class="experiment-settings-table" aria-label="Advanced run settings">
                    <thead><tr><th scope="col">Settings</th><th v-for="run in runs" :key="run.id" scope="col">{{ columnNames.get(run.id) }}</th></tr></thead>
                    <tbody><tr v-for="row in advancedRows" :key="row.wire">
                      <th scope="row">{{ row.label }}</th><td v-for="run in runs" :key="run.id">{{ valueFor(run, row) }}</td>
                    </tr></tbody>
                  </table></AcornTable>
                </AcornDisclosure>
              </AcornStack>
              </DrawerRegion>
            </section>
            <section v-for="kind in experimentResourceKinds" :key="kind.id" :data-acorn-tabs-panel="kind.id">
              <DrawerRegion class="experiment-settings-region"><AcornStack class="experiment-settings-panel" gap="--acorn-space-md">
                <div class="experiment-settings-filters">
                  <AcornFormField class="experiment-settings-filter-field" :label="`Search ${kind.label.toLowerCase()}`">
                    <AcornSearchInput size="sm"><AcornInput size="sm"><input type="text" role="searchbox" v-model="filters[kind.id].query" /></AcornInput></AcornSearchInput>
                  </AcornFormField>
                  <AcornFormField v-if="runs.length > 1" label="Compare with pinned" class="experiment-settings-filter-field experiment-settings-pair-field">
                    <AcornSelect size="sm" :value="filters[kind.id].pair || 'all'" controlled
                      @select-change-request="filters[kind.id].pair = $event.detail.value === 'all' ? '' : $event.detail.value ?? ''">
                      <select data-acorn-select-control>
                        <option value="all">All agents</option>
                        <option v-for="run in runs.slice(1)" :key="run.id" :value="run.id">{{ runLabel(run) }} · {{ run.name }}</option>
                      </select>
                    </AcornSelect>
                  </AcornFormField>
                  <AcornCheckbox v-if="runs.length > 1">
                    <label><input v-model="filters[kind.id].differences" type="checkbox" :disabled="!matrices[kind.id].comparable" />Differences only</label>
                  </AcornCheckbox>
                </div>
                <AcornTable v-if="matrices[kind.id].rows.length" class="experiment-settings-scroll experiment-settings-matrix experiment-settings-sticky" row-dividers="all"
                  tabindex="0" role="region" :aria-label="`${kind.label} comparison`">
                  <table v-responsive-columns="tableColumns.settingsRuns" class="experiment-settings-table" :aria-label="`${kind.label} assignments`">
                    <thead><tr><th scope="col">{{ kind.label }}</th>
                      <th v-for="run in matrices[kind.id].runs" :key="run.id" scope="col">{{ columnNames.get(run.id) }}</th>
                    </tr></thead>
                    <tbody><tr v-for="row in matrices[kind.id].rows" :key="row.resource.id">
                      <th scope="row"><AcornButton class="experiment-settings-action" variant="link" size="sm">
                        <button type="button" aria-haspopup="dialog" @click="detail = { kind: kind.id, resource: row.resource, opener: $event.currentTarget as HTMLElement }"><span class="experiment-resource-name">{{ row.resource.name }}</span></button>
                      </AcornButton></th>
                      <td v-for="(status, index) in row.status" :key="matrices[kind.id].runs[index].id">
                        <template v-if="status"><AppIcon name="status.success" /><span class="sr-only">Assigned</span></template>
                        <AcornText v-else-if="status === false" tone="secondary"><span aria-hidden="true">—</span><span class="sr-only">Not assigned</span></AcornText>
                        <AcornText v-else tone="secondary" size="sm"><span>Unavailable</span></AcornText>
                      </td>
                    </tr></tbody>
                  </table>
                </AcornTable>
                <AcornText v-else tone="secondary" role="status"><p>{{ filters[kind.id].query.trim() ? 'No matching assignments.' :
                  matrices[kind.id].comparable && filters[kind.id].differences ? 'No differences in assignments.' : 'No assignments to show.' }}</p></AcornText>
              </AcornStack></DrawerRegion>
            </section>
            <section data-acorn-tabs-panel="instructions">
              <DrawerRegion class="experiment-settings-region"><AcornStack class="experiment-settings-panel" gap="--acorn-space-md">
                <AcornFormField label="Instruction section" class="experiment-settings-section-field">
                  <AcornSelect size="sm" :value="selectedSection" controlled @select-change-request="section = $event.detail.value">
                    <select data-acorn-select-control>
                      <option v-for="[id, label] in sections" :key="id" :value="id">{{ label }}</option>
                      <option :value="fullText">Full text</option>
                    </select>
                  </AcornSelect>
                </AcornFormField>
                <AcornTable class="experiment-settings-scroll experiment-settings-sticky" row-dividers="all"
                  tabindex="0" role="region" aria-label="Instructions comparison"><table v-responsive-columns="tableColumns.instructionsRuns" class="experiment-settings-table" aria-label="Run instructions">
                  <thead><tr><th v-for="{ run } in instructionRuns" :key="run.id" scope="col">{{ columnNames.get(run.id) }}</th></tr></thead>
                  <tbody><tr><td v-for="run in instructionRuns" :key="run.run.id">
                    <AcornText v-if="instructionText(run)"><p class="experiment-instructions-text">{{ instructionText(run) }}</p></AcornText>
                    <AcornText v-else tone="secondary" size="sm"><p>{{ run.text === null ? 'Instructions unavailable' : selectedSection === fullText ? 'No instructions' : 'No instructions in this section' }}</p></AcornText>
                  </td></tr></tbody>
                </table></AcornTable>
              </AcornStack></DrawerRegion>
            </section>
          </div>
        </AcornTabs>
  </CollectionDetailDrawer>
  <SkillDetailsPanel v-if="detail && skill" :view="skill"
    :assignment="{ drawerId: 'experiment-skill-details', returnFocus: detail.opener }" @close="closeDetail" @retry="skillRevision++" />
  <CollectionDetailDrawer v-else-if="detail" :label="detail.resource.name" dismiss-label="Close resource details" size="sm"
    :initial-focus="detailHeading" :return-focus="detail.opener" @close="closeDetail">
    <template #heading><AcornHeading size="sm"><h2 ref="detailHeading" data-acorn-drawer-title tabindex="-1">{{ detail.resource.name }}</h2></AcornHeading></template>
    <AcornBox inset="md"><AcornStack>
      <AcornText tone="secondary" size="sm"><p>{{ detailType }}</p></AcornText>
      <AcornText v-if="detail.resource.description"><p>{{ detail.resource.description }}</p></AcornText>
      <AcornInformationList><dl><div><dt>Assigned to</dt><dd>{{ assignedRuns.map(run => run.name + ' · ' + runLabel(run)).join(', ') }}</dd></div></dl></AcornInformationList>
    </AcornStack></AcornBox>
  </CollectionDetailDrawer>
</template>

<style scoped>
.experiment-settings-tabs > [data-acorn-tabs-list] { overflow-x: auto; }
.experiment-settings-tabs > [data-acorn-tabs-panels] { margin-block-start: var(--acorn-space-md); }
.experiment-settings-comparisons,
.experiment-settings-comparisons [data-acorn-tabs-panels],
.experiment-settings-comparisons [data-acorn-tabs-panel]:not([data-acorn-tabs-inactive]),
.experiment-settings-comparisons [data-acorn-tabs-panel]:not([data-acorn-tabs-inactive]) .experiment-settings-region,
.experiment-settings-comparisons [data-acorn-tabs-panel]:not([data-acorn-tabs-inactive]) .experiment-settings-panel {
  display: flex;
  flex-direction: column;
  min-block-size: 0;
}
.experiment-settings-region, .experiment-settings-panel { flex: 1; }
.experiment-settings-comparisons { overflow: auto; }
.experiment-settings-comparisons > [data-acorn-tabs-list],
.experiment-settings-comparisons .experiment-settings-filters,
.experiment-settings-comparisons .experiment-settings-section-field { flex-shrink: 0; }
.experiment-settings-comparisons .experiment-settings-sticky { flex-shrink: 1; min-block-size: 6rem; }
.experiment-settings-filters { display: flex; flex-wrap: wrap; align-items: end; gap: var(--acorn-space-md); }
.experiment-settings-filters > *, .experiment-settings-section-field { max-inline-size: 100%; }
.experiment-settings-filter-field { inline-size: 16rem; }
.experiment-settings-section-field { inline-size: 18rem; }
.experiment-settings-scroll { display: block; overflow: auto; }
.experiment-settings-table {
  inline-size: 100%;
  table-layout: fixed;
}
.experiment-settings-table :is(th, td) {
  min-inline-size: 9rem;
  vertical-align: top;
  white-space: normal;
  overflow-wrap: anywhere;
}
.experiment-settings-table:has(th:nth-child(2)) { min-inline-size: 22rem; }
.experiment-settings-table:has(th:nth-child(3)) { min-inline-size: 32rem; }
.experiment-settings-table:has(th:nth-child(4)) { min-inline-size: 41rem; }
.experiment-settings-table acorn-text { display: block; }
.experiment-resource-name { white-space: normal; text-align: start; overflow-wrap: anywhere; }
.experiment-settings-matrix .experiment-settings-table:has(th:nth-child(3):last-child) { min-inline-size: 22rem; }
.experiment-settings-matrix .experiment-settings-table:has(th:nth-child(4)) { min-inline-size: 31rem; }
.experiment-settings-sticky { overscroll-behavior: contain; }
.experiment-settings-sticky thead th { position: sticky; z-index: 1; inset-block-start: 0; }
.experiment-instructions-text { white-space: pre-wrap; }
@media (max-width: 600px) {
  .experiment-settings-pair-field { inline-size: 10rem; }
  .experiment-settings-matrix .experiment-settings-table:not(:has(th:nth-child(4))) thead th:first-child { inline-size: 44%; }
}
</style>

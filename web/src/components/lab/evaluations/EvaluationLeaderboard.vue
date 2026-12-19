<script setup lang="ts">
import { computed, ref, shallowRef, watch } from "vue";
import { tableColumns, vResponsiveColumns } from '../../tables/responsive-columns';
import { AcornBadge, AcornButton, AcornCard, AcornCollection, AcornMenu, AcornMenuItem, AcornModelChip, AcornStack, AcornTable } from "@esconsulting-io/acorn-ui-vue";
import type { CollectionRowActivateRequestDetail, CollectionValue, FilterSetChangeDetail, FilterSetValue, MenuSelectDetail } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import TableRecordIdentity from "../../tables/TableRecordIdentity.vue";
import type { CandidateStats, ParetoAxis } from "../../../lib/evaluations/analysis";
import { choiceFilter, emptyFilters, filterChoices } from "../../../lib/collection-filters";
import type { Metric } from "../../../lib/evaluations/contracts";
import { candidateIdentity, formatCount, formatRatio, formatSeconds, formatUsd, metricLabel } from "./evaluation-format";

const props = defineProps<{
  stats: readonly CandidateStats[]; frontier: readonly string[]; bestValue: string | null; target: number | null;
  selected: string | null; axis: ParetoAxis;
  label: (position: number) => string; reasoning: (position: number) => string | undefined;
}>();
const emit = defineEmits<{ candidate: [position: number, opener: HTMLElement] }>();
const baseline = defineModel<string | null>("baseline", { required: true });
type SortKey = "accuracy" | "candidate" | ParetoAxis;
const sort = ref<{ key: SortKey; descending: boolean }>({ key: "accuracy", descending: true });
watch(() => props.axis, key => {
  sort.value = { key, descending: false };
});
const filters = shallowRef<FilterSetValue>(emptyFilters);
const filterFields = computed(() => [
  choiceFilter("frontier", "Frontier only", [{ id: "yes", label: "Frontier only" }]),
  choiceFilter("target", "Meets target", [{
    id: "yes", disabled: props.target === null,
    label: props.target === null ? "Judged accuracy target unavailable" : `At least ${props.target}% judged accuracy`,
  }]),
]);
const frontierOnly = computed(() => filterChoices(filters.value, "frontier").includes("yes"));
const meetsTarget = computed(() => filterChoices(filters.value, "target").includes("yes"));
const onFrontier = computed(() => new Set(props.frontier));
const rank = computed(() => new Map([...props.stats].sort((a, b) => (b.accuracy ?? -1) - (a.accuracy ?? -1) || a.position - b.position)
  .map((item, index) => [item.id, index + 1])));
const baselineStats = computed(() => props.stats.find(item => item.id === baseline.value));
function selectBaseline({ detail }: CustomEvent<MenuSelectDetail>) {
  if (detail.path[0] === "choose-baseline") baseline.value = detail.value;
  else if (detail.value === "clear-baseline") baseline.value = null;
}
const sortValue = (item: CandidateStats, key: SortKey) => key === "accuracy" ? item.accuracy : key === "cost" ? item.costPerAttempt
  : key === "latency" ? item.latencyP50 : key === "tokens" ? item.tokensPerAttempt : null;
const rows = computed(() => {
  const candidates = props.stats.filter(item => (!frontierOnly.value || onFrontier.value.has(item.id)) &&
    (!meetsTarget.value || props.target === null || (item.accuracy ?? -1) * 100 >= props.target));
  const identities = candidates.map(item => {
    const label = props.label(item.position);
    const effort = item.modelId ? props.reasoning(item.position) : undefined;
    return { item, ...candidateIdentity(label, effort) };
  });
  const { key, descending } = sort.value;
  return identities.sort((a, b) => {
    if (key === "candidate") return (descending ? -1 : 1) * a.name.localeCompare(b.name);
    const left = sortValue(a.item, key), right = sortValue(b.item, key);
    if (left === null || right === null) return left === right ? a.item.position - b.item.position : left === null ? 1 : -1;
    return (descending ? right - left : left - right) || a.item.position - b.item.position;
  });
});
function toggleSort(key: SortKey) {
  sort.value = sort.value.key === key ? { key, descending: !sort.value.descending } : { key, descending: key === "accuracy" };
}
const ariaSort = (key: SortKey) => sort.value.key === key ? sort.value.descending ? "descending" : "ascending" : undefined;
const columns = [
  { key: "candidate", label: "Candidate" },
  { key: "accuracy", label: "Judged accuracy" }, { key: "cost", label: "Cost per attempt" },
  { key: "latency", label: "Latency p50 · p90" }, { key: "tokens", label: "Tokens per attempt" },
] as const;
const collection = computed<CollectionValue>(() => ({
  title: "Leaderboard",
  placement: "embedded",
  header: "hidden",
  headingLevel: 4,
  showClearFilters: frontierOnly.value || meetsTarget.value,
  filterSet: { label: "Filter candidates", fields: filterFields.value, value: filters.value },
  result: rows.value.length ? { state: "ready" } : { state: "no-results", heading: "No candidates match these filters" },
}));
function updateFilters({ detail }: CustomEvent<FilterSetChangeDetail>) {
  if (detail.validation.valid) filters.value = detail.value;
}
function openRow({ detail }: CustomEvent<CollectionRowActivateRequestDetail>) {
  const candidate = props.stats.find(item => item.id === detail.id);
  if (candidate) emit("candidate", candidate.position, detail.row);
}
function delta(item: CandidateStats) {
  const base = baselineStats.value;
  if (!base || base.id === item.id || item.accuracy === null || base.accuracy === null) return null;
  const points = (item.accuracy - base.accuracy) * 100;
  return `${points >= 0 ? "+" : "−"}${Math.abs(points).toLocaleString(undefined, { maximumFractionDigits: 1 })} pts`;
}
function costRatio(item: CandidateStats) {
  const base = baselineStats.value;
  if (!base || base.id === item.id || !item.costPerAttempt || !base.costPerAttempt) return null;
  return `${(item.costPerAttempt / base.costPerAttempt).toLocaleString(undefined, { maximumFractionDigits: 1 })}× baseline`;
}
function comparisonValue(value: Metric, base: Metric | undefined) {
  if (!base || value.value === null || base.value === null || value.status !== "available" || base.status !== "available") return null;
  const change: Metric = { ...value, value: value.value - base.value };
  return `${change.value! >= 0 ? "+" : ""}${metricLabel(change)}`;
}
</script>
<template>
  <AcornCard role="region" aria-labelledby="evaluation-leaderboard-heading">
    <div slot="header" class="evaluation-leaderboard-header">
      <AcornHeading size="lg"><h3 id="evaluation-leaderboard-heading">Leaderboard</h3></AcornHeading>
      <AcornMenu v-if="stats.length" label="Leaderboard options" placement="bottom-end" @menu-select="selectBaseline">
        <AcornButton variant="secondary" size="icon-sm">
          <button type="button" data-acorn-menu-trigger aria-label="Leaderboard options">
            <AppIcon name="action.more" data-acorn-button-icon="start" />
          </button>
        </AcornButton>
        <div data-acorn-menu-content hidden>
          <AcornMenuItem value="choose-baseline"><AppIcon name="page.analytics" /><span>Display deltas against a baseline agent</span></AcornMenuItem>
          <AcornMenu submenu-for="choose-baseline" label="Baseline agent">
            <div data-acorn-menu-content hidden>
              <AcornMenuItem v-for="item in stats" :key="item.id" :value="item.id" role="menuitemradio" :aria-checked="item.id === baseline">
                <AppIcon name="page.agents" /><span>{{ label(item.position) }}</span>
              </AcornMenuItem>
            </div>
          </AcornMenu>
          <AcornMenuItem v-if="baseline !== null" value="clear-baseline"><AppIcon name="action.reset" /><span>Hide baseline deltas</span></AcornMenuItem>
        </div>
      </AcornMenu>
    </div>
    <AcornStack gap="sm">
      <AcornCollection :value="collection" @collection-filter-change-request="updateFilters"
        @collection-clear-request="filters = emptyFilters" @collection-row-activate-request="openRow">
        <AcornTable density="compact" identity-size="compact" row-dividers="header-only" class="evaluation-leaderboard-scroll">
          <table v-responsive-columns="tableColumns.leaderboard" class="evaluation-leaderboard" aria-label="Candidate comparison" aria-describedby="evaluation-leaderboard-heading">
            <thead>
              <tr>
                <th scope="col" data-acorn-table-numeric>Rank</th>
                <th v-for="column in columns" :key="column.key" scope="col" :data-acorn-table-numeric="column.key === 'candidate' ? undefined : ''" :aria-sort="ariaSort(column.key)">
                  <button type="button" data-acorn-table-header-action @click="toggleSort(column.key)">
                    {{ column.label }}
                    <AppIcon :name="sort.key === column.key ? sort.descending ? 'action.sort-desc' : 'action.sort-asc' : 'action.sort'" />
                  </button>
                </th>
                <th scope="col" data-acorn-table-numeric>Progress</th>
                <th v-if="baseline !== null" scope="col" data-acorn-table-numeric>Δ accuracy</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="{ item, name, modelLabel, effort } in rows" :key="item.id" :data-acorn-collection-row="item.id"
                :aria-selected="item.id === selected ? 'true' : 'false'"
                :aria-label="`${name}, rank ${rank.get(item.id)}${item.id === selected ? ', selected' : ''}`">
                <td data-acorn-table-numeric>{{ rank.get(item.id) }}</td>
                <th scope="row">
                  <div class="evaluation-leaderboard-candidate">
                    <TableRecordIdentity :name="name" :action-label="name" :aria-expanded="item.id === selected"
                      @activate="emit('candidate', item.position, $event.currentTarget as HTMLElement)">
                      <template v-if="item.modelId" #label>
                        <AcornModelChip :model="item.modelId" :label="modelLabel" size="sm"
                          :reasoning-effort="effort" presentation="inline" />
                      </template>
                    </TableRecordIdentity>
                    <AcornBadge v-if="item.id === bestValue" class="evaluation-leaderboard-badge evaluation-leaderboard-best" size="sm" tone="success">Best value at target</AcornBadge>
                    <AcornBadge v-else-if="onFrontier.has(item.id)" class="evaluation-leaderboard-badge" size="sm" tone="info">Frontier</AcornBadge>
                    <AcornBadge v-if="item.id === baseline" class="evaluation-leaderboard-badge" size="sm" tone="neutral">Baseline</AcornBadge>
                  </div>
                </th>
                <td data-acorn-table-numeric>{{ formatRatio(item.accuracy) }}</td>
                <td data-acorn-table-numeric>
                  <div>{{ formatUsd(item.costPerAttempt) }}</div>
                  <AcornText v-if="costRatio(item)" size="sm" tone="secondary"><span>{{ costRatio(item) }}</span></AcornText>
                  <AcornText v-if="baselineStats && item !== baselineStats && comparisonValue(item.report.cost, baselineStats.report.cost)" size="sm" tone="secondary">
                    <span>{{ comparisonValue(item.report.cost, baselineStats.report.cost) }}</span>
                  </AcornText>
                </td>
                <td data-acorn-table-numeric>
                  <div>{{ formatSeconds(item.latencyP50) }} · {{ formatSeconds(item.latencyP90) }}</div>
                  <AcornText v-if="baselineStats && item !== baselineStats && comparisonValue(item.report.latency, baselineStats.report.latency)" size="sm" tone="secondary">
                    <span>mean {{ comparisonValue(item.report.latency, baselineStats.report.latency) }}</span>
                  </AcornText>
                </td>
                <td data-acorn-table-numeric>{{ formatCount(item.tokensPerAttempt) }}</td>
                <td data-acorn-table-numeric>{{ formatCount(item.scored) }}/{{ formatCount(item.planned) }}</td>
                <td v-if="baseline !== null" data-acorn-table-numeric>
                  <div>{{ delta(item) ?? "—" }}</div>
                  <AcornText v-if="baselineStats && item !== baselineStats && comparisonValue(item.report.planned_task_success, baselineStats.report.planned_task_success)" size="sm" tone="secondary">
                    <span>task success {{ comparisonValue(item.report.planned_task_success, baselineStats.report.planned_task_success) }}</span>
                  </AcornText>
                </td>
              </tr>
            </tbody>
          </table>
        </AcornTable>
      </AcornCollection>
    </AcornStack>
  </AcornCard>
</template>
<style scoped>
.evaluation-leaderboard-header { display: flex; align-items: center; justify-content: space-between; gap: var(--acorn-space-sm); }
.evaluation-leaderboard-scroll { overflow-x: auto; max-inline-size: 100%; }
.evaluation-leaderboard { min-inline-size: 56rem; }
.evaluation-leaderboard thead th { white-space: nowrap; }
.evaluation-leaderboard-candidate { display: flex; align-items: center; gap: var(--acorn-space-xs); min-inline-size: 15.5rem; }
.evaluation-leaderboard-badge { flex: none; }
.evaluation-leaderboard-best { margin-inline-start: calc(var(--acorn-space-sm) - var(--acorn-space-xs)); }
</style>

<script setup lang="ts">
import { useNarrowCollection } from "./useNarrowCollection";
import type { Run } from "../../../lib/evaluations/contracts";
import { computed, ref, shallowRef, watch } from "vue";
import { tableColumns, vResponsiveColumns } from '../../tables/responsive-columns';
import { AcornBadge, AcornButton, AcornCard, AcornCollection, AcornMenu, AcornMenuItem, AcornModelChip, AcornStack, AcornTable } from "@es-agentflow/acorn-ui-vue";
import type { CollectionRowActivateRequestDetail, CollectionValue, FilterSetChangeDetail, FilterSetValue, MenuSelectDetail } from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import TableRecordIdentity from "../../tables/TableRecordIdentity.vue";
import { judgeAgreement, type CandidateStats, type ParetoAxis } from "../../../lib/evaluations/analysis";
import { choiceFilter, emptyFilters, filterChoices } from "../../../lib/collection-filters";
import type { Metric } from "../../../lib/evaluations/contracts";
import { candidateIdentity, formatCount, formatRatio, formatSeconds, formatUsd, metricLabel } from "./evaluation-format";

const props = defineProps<{
  agreement?: boolean;
  queued: boolean; running: boolean;
  questions: number;
  summary?: Run["repetition_summary"];
  stats: readonly CandidateStats[]; frontier: readonly string[]; bestValue: string | null; target: number | null;
  selected: string | null; axis: ParetoAxis;
  label: (position: number) => string; reasoning: (position: number) => string | undefined;
}>();
const emit = defineEmits<{ changes: [change: string, position: number]; candidate: [position: number, opener: HTMLElement] }>();
const { collectionHost, narrow } = useNarrowCollection(480);
const compact = computed(() => props.stats.length === 1 || props.agreement || !!props.summary || props.queued);
const showInterval = computed(() => compact.value && props.stats.length > 1 && !props.agreement && props.stats.some(s => s.interval));
const paired = computed(() => props.stats.some(item => item.changes));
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
const rank = computed(() => new Map(props.stats.filter(item => item.accuracy !== null).sort((a, b) => (b.accuracy ?? -1) - (a.accuracy ?? -1) || a.position - b.position)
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
    const effort = item.modelId && !props.agreement ? props.reasoning(item.position) : undefined;
    return { item, match: props.agreement ? judgeAgreement(item) : null, ...candidateIdentity(label, effort) };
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
  { key: "latency", label: "Latency p50 / p90" }, { key: "tokens", label: "Tokens per attempt" },
] as const;
const collection = computed<CollectionValue>(() => ({
  title: "Leaderboard",
  placement: "embedded",
  header: "hidden",
  headingLevel: 4,
  showClearFilters: frontierOnly.value || meetsTarget.value,
  filterSet: compact.value ? undefined : { label: "Filter candidates", fields: filterFields.value, value: filters.value },
  result: rows.value.length ? { state: "ready" } : { state: "no-results", heading: "No candidates match these filters" },
}));
function updateFilters({ detail }: CustomEvent<FilterSetChangeDetail>) {
  if (detail.validation.valid) filters.value = detail.value;
}
function openRow({ detail }: CustomEvent<CollectionRowActivateRequestDetail>) {
  const candidate = props.stats.find(item => item.id === detail.id);
  if (candidate) emit("candidate", candidate.position, detail.row);
}
function delta(item: CandidateStats, metric: "accuracy" | "taskSuccess" = "accuracy") {
  const base = baselineStats.value;
  if (!base || base.id === item.id || item[metric] === null || base[metric] === null) return null;
  if (metric === "taskSuccess") {
    if (item.report.planned_task_success.status !== "available" || base.report.planned_task_success.status !== "available") return null;
    if (item.taskSuccess === item.accuracy && base.taskSuccess === base.accuracy) return null;
  }
  const points = (item[metric] - base[metric]) * 100;
  if (points === 0) return "0 pts";
  return `${points > 0 ? "+" : "−"}${Math.abs(points).toLocaleString(undefined, { maximumFractionDigits: 1 })} pts`;
}
function costRatio(item: CandidateStats) {
  const base = baselineStats.value;
  if (!base || base.id === item.id || !item.costPerAttempt || !base.costPerAttempt) return null;
  return `${(item.costPerAttempt / base.costPerAttempt).toLocaleString(undefined, { maximumFractionDigits: 1 })}× baseline`;
}
function comparisonValue(value: Metric, base: Metric | undefined) {
  if (!base || value.value === base.value || value.value === null || base.value === null || value.status !== "available" || base.status !== "available") return null;
  const change: Metric = { ...value, value: value.value - base.value };
  return `${change.value! >= 0 ? "+" : ""}${metricLabel(change)}`;
}
</script>
<template>
  <AcornCard role="region" aria-labelledby="evaluation-leaderboard-heading">
    <div slot="header" class="evaluation-leaderboard-header">
      <AcornHeading size="lg"><h3 id="evaluation-leaderboard-heading">{{ agreement ? "Agreement with reference verdicts" : stats.length === 1 ? "Result" : queued ? "Candidates" : running ? "Results so far" : "Leaderboard" }}</h3></AcornHeading>
      <slot name="actions" />
      <AcornMenu v-if="stats.length && !compact" label="Leaderboard options" placement="bottom-end" @menu-select="selectBaseline">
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
          <AcornMenuItem v-if="baseline !== null && !narrow" value="clear-baseline"><AppIcon name="action.reset" /><span>Hide baseline deltas</span></AcornMenuItem>
        </div>
      </AcornMenu>
    </div>
    <AcornStack gap="sm">
      <AcornText v-if="compact && !queued" size="sm" tone="secondary"><p>{{ questions }} {{ questions === 1 ? 'question' : 'questions' }}<template v-if="summary"> with {{ summary.trials_per_question }} trials each</template></p></AcornText>
      <AcornText v-if="paired && !stats.some(item => item.changes?.significant)" size="sm"><p>No statistically significant improvement over baseline.</p></AcornText>
      <AcornCollection ref="collectionHost" :value="collection" @collection-filter-change-request="updateFilters"
        @collection-clear-request="filters = emptyFilters" @collection-row-activate-request="openRow">
        <AcornTable density="compact" identity-size="compact" row-dividers="header-only" class="evaluation-leaderboard-scroll">
          <table v-responsive-columns="compact ? tableColumns.evaluationSummary : tableColumns.leaderboard" class="evaluation-leaderboard" :class="{ 'evaluation-leaderboard-compact': compact || narrow }" aria-label="Candidate comparison" aria-describedby="evaluation-leaderboard-heading">
            <thead>
              <tr>
                <th v-if="!compact && !narrow" scope="col" data-acorn-table-numeric>Rank</th>
                <th v-for="column in narrow ? columns.slice(0, 1) : compact ? columns.slice(0, 2) : columns" :key="column.key" scope="col" :data-acorn-table-numeric="column.key === 'candidate' ? undefined : ''" :aria-sort="ariaSort(column.key)">
                  <button type="button" data-acorn-table-header-action @click="toggleSort(column.key)">
                    {{ agreement && column.key === 'accuracy' ? 'Agreement' : column.label }}
                    <AppIcon :name="sort.key === column.key ? sort.descending ? 'action.sort-desc' : 'action.sort-asc' : 'action.sort'" />
                  </button>
                </th>
                <template v-if="agreement && !narrow">
                  <th scope="col" data-acorn-table-numeric>False passes</th>
                  <th scope="col" data-acorn-table-numeric>False failures</th>
                </template>
                <th v-if="showInterval && !narrow" scope="col" data-acorn-table-numeric>95% confidence interval</th>
                <th v-if="paired" scope="col">Question changes</th>
                <th v-if="!compact && !narrow" scope="col" data-acorn-table-numeric>Progress</th>
                <th v-if="baseline !== null && !narrow" scope="col" data-acorn-table-numeric>Δ accuracy</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="{ item, match, name, modelLabel, effort } in rows" :key="item.id" :data-acorn-collection-row="item.id"
                :aria-selected="item.id === selected ? 'true' : 'false'"
                :aria-label="compact ? name : `${name}, ${rank.has(item.id) ? `rank ${rank.get(item.id)}` : 'unranked'}`">
                <td v-if="!compact && !narrow" data-acorn-table-numeric>{{ rank.get(item.id) ?? "—" }}</td>
                <th scope="row">
                  <div class="evaluation-leaderboard-candidate" :class="{ 'candidate-wrap': narrow }">
                    <TableRecordIdentity :name="name" :action-label="name" :aria-expanded="item.id === selected"
                      @activate="emit('candidate', item.position, $event.currentTarget as HTMLElement)">
                      <template v-if="narrow" #label><AcornText><span class="record-name">{{ name }}</span></AcornText></template>
                      <template v-else-if="item.modelId && !agreement" #label>
                        <AcornModelChip :model="item.modelId" :label="modelLabel" size="sm"
                          :reasoning-effort="effort" presentation="inline" />
                      </template>
                    </TableRecordIdentity>
                    <AcornBadge v-if="!compact && item.id === bestValue" class="evaluation-leaderboard-badge evaluation-leaderboard-best" size="sm" tone="success">Best value at target</AcornBadge>
                    <AcornBadge v-else-if="!compact && onFrontier.has(item.id)" class="evaluation-leaderboard-badge" size="sm" tone="info">Frontier</AcornBadge>
                    <AcornBadge v-if="item.id === baseline" class="evaluation-leaderboard-badge" size="sm" tone="neutral">Baseline</AcornBadge>
                  </div>
                  <AcornText v-if="narrow" size="sm" tone="secondary"><p>
                    <template v-if="match?.scored">
                      {{ match.passed }}/{{ match.scored }} matched<br>
                      False passes {{ match.false_passes ?? '—' }}<br>
                      False failures {{ match.false_failures ?? '—' }}
                    </template>
                    <template v-else-if="!agreement && item.judged">{{ item.counts.pass }}/{{ item.judged }} passed<template v-if="showInterval && item.interval"><br>95% interval {{ formatRatio(item.interval.low) }} – {{ formatRatio(item.interval.high) }}</template></template>
                    <template v-else>No scores yet</template>
                    <template v-if="!compact && (item.costPerAttempt !== null || item.latencyP90 !== null)">
                      <br><span v-if="item.costPerAttempt !== null" data-acorn-table-numeric>{{ formatUsd(item.costPerAttempt) }} per attempt</span>
                      <template v-if="item.costPerAttempt !== null && item.latencyP90 !== null">, </template>
                      <span v-if="item.latencyP90 !== null" data-acorn-table-numeric>p90 {{ formatSeconds(item.latencyP90) }}</span>
                    </template>
                  </p></AcornText>
                </th>
                <td v-if="!narrow" data-acorn-table-numeric>
                  {{ match ? (match.scored ? match.passed + '/' + match.scored : "—")
                    : running || stats.length === 1 || item.accuracy === null ? (item.judged ? item.counts.pass + '/' + item.judged : "—") : formatRatio(item.accuracy) }}
                  <AcornText v-if="match && item.planned !== null && match.scored < item.planned" size="sm" tone="secondary">
                    <span>{{ match.scored }}/{{ item.planned }} scored</span>
                  </AcornText>
                </td>
                <template v-if="agreement && !narrow">
                  <td data-acorn-table-numeric>{{ match?.false_passes ?? '—' }}</td>
                  <td data-acorn-table-numeric>{{ match?.false_failures ?? '—' }}</td>
                </template>
                <td v-if="showInterval && !narrow" data-acorn-table-numeric>{{ item.interval ? formatRatio(item.interval.low) + ' – ' + formatRatio(item.interval.high) : '—' }}</td>
                <td v-if="paired">
                  <template v-if="item.changes">
                    <AcornText v-if="item.changes.significant" size="sm"><p>Significant improvement</p></AcornText>
                    <AcornButton v-for="change in (['Regressed', 'Improved'] as const)" :key="change" variant="link" size="sm">
                      <button type="button" :disabled="!(change === 'Regressed' ? item.changes.regressed : item.changes.improved)" @click.stop="emit('changes', change, item.position)">
                        {{ change === 'Regressed' ? item.changes.regressed : item.changes.improved }} {{ change.toLowerCase() }}
                      </button>
                    </AcornButton>
                  </template>
                  <template v-else>Baseline</template>
                </td>
                <template v-if="!compact && !narrow">
                <td data-acorn-table-numeric>
                  <div>{{ formatUsd(item.costPerAttempt) }}</div>
                  <AcornText v-if="costRatio(item)" size="sm" tone="secondary"><span>{{ costRatio(item) }}</span></AcornText>
                  <AcornText v-if="baselineStats && item !== baselineStats && comparisonValue(item.report.cost, baselineStats.report.cost)" size="sm" tone="secondary">
                    <span>{{ comparisonValue(item.report.cost, baselineStats.report.cost) }}</span>
                  </AcornText>
                </td>
                <td data-acorn-table-numeric>
                  <div>{{ formatSeconds(item.latencyP50) }} / {{ formatSeconds(item.latencyP90) }}</div>
                  <AcornText v-if="baselineStats && item !== baselineStats && comparisonValue(item.report.latency, baselineStats.report.latency)" size="sm" tone="secondary">
                    <span>mean {{ comparisonValue(item.report.latency, baselineStats.report.latency) }}</span>
                  </AcornText>
                </td>
                <td data-acorn-table-numeric>{{ formatCount(item.tokensPerAttempt) }}</td>
                <td data-acorn-table-numeric>{{ formatCount(item.scored) }}/{{ formatCount(item.planned) }}</td>
                </template>
                <td v-if="baseline !== null && !narrow" data-acorn-table-numeric>
                  <div>{{ delta(item) ?? "—" }}</div>
                  <AcornText v-if="delta(item, 'taskSuccess')" size="sm" tone="secondary">
                    <span>task success {{ delta(item, 'taskSuccess') }}</span>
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
.record-name { white-space: normal; overflow-wrap: anywhere; }
.evaluation-leaderboard-header { display: flex; align-items: center; flex-wrap: wrap; gap: var(--acorn-space-sm); }
.evaluation-leaderboard-header > :first-child { margin-inline-end: auto; }
.evaluation-leaderboard-scroll { overflow-x: auto; max-inline-size: 100%; }
.evaluation-leaderboard:not(.evaluation-leaderboard-compact) { min-inline-size: 56rem; }
.evaluation-leaderboard-compact .evaluation-leaderboard-candidate { min-inline-size: 8rem; }
.evaluation-leaderboard thead th { white-space: nowrap; }
.evaluation-leaderboard-candidate { display: flex; align-items: center; gap: var(--acorn-space-xs); min-inline-size: 15.5rem; }
.candidate-wrap { flex-wrap: wrap; }
.evaluation-leaderboard-badge { flex: none; }
.evaluation-leaderboard-best { margin-inline-start: calc(var(--acorn-space-sm) - var(--acorn-space-xs)); }
</style>

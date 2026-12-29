<script setup lang="ts">
import { computed, shallowRef, watch } from 'vue';
import {
  AcornButton, AcornCard, AcornEmptyState, AcornContentSection, AcornHeading, AcornInformationList,
  AcornLoadingIndicator, AcornStack, AcornTable, AcornText,
} from '@es-agentflow/acorn-ui-vue';
import type { ChatQuestionSetContext } from '../../lib/chat-question-set';
import { candidateStats, type CandidateStats } from '../../lib/evaluations/analysis';
import { evaluationsPath } from '../../lib/evaluations/contracts';
import { formatModelName } from '../../lib/model-display';
import { partialCost, formatRatio, formatSeconds, formatUsd, displayLabel, evaluationTitle } from '../lab/evaluations/evaluation-format';
import AppIcon from '../AppIcon.vue';

const props = defineProps<{ runId: string; context: ChatQuestionSetContext }>();
const result = shallowRef<{ name: string; partialCost: string | null; stats: CandidateStats[]; labels: Map<number,string>; agreement: boolean }>();
const metric = computed(() => result.value?.agreement ? 'Agreement' : 'Matched passes');
const matched = computed(() => result.value?.stats[0]?.report.matched);
const summary = computed(() => {
  const candidates = result.value?.stats;
  if (!candidates || candidates.length < 2 || !matched.value) return;
  const { scored } = matched.value;
  if (!scored) return 'No attempts were scored for every configuration.';

  const scores: number[] = [];
  for (const { report: candidate } of candidates) {
    if (candidate.matched?.scored !== scored) return;
    scores.push(candidate.matched.passed);
  }
  const low = Math.min(...scores);
  const high = Math.max(...scores);
  return low === high
    ? `${metric.value} tied at ${low} of ${scored} across all configurations.`
    : `${metric.value} ranged from ${low} to ${high} out of ${scored}.`;
});
const failed = shallowRef(false);
const path = computed(() => evaluationsPath + '?run=' + encodeURIComponent(props.runId));
const retry = shallowRef(0);
watch(() => [props.runId, props.context.repository.key, retry.value], async (_, _old, cleanup) => {
  const request = new AbortController();
  cleanup(() => request.abort());
  result.value = undefined;
  failed.value = false;
  try {
    const { repository } = props.context;
    const run = await repository.run(props.runId, request.signal);
    const report = await repository.report(run, request.signal);
    const labels = new Map<number,string>();
    for (const question of run.questions) {
      for (const attempt of question.candidate_attempts) {
        if (labels.has(attempt.candidate_position)) continue;
        labels.set(attempt.candidate_position, attempt.label ? displayLabel(attempt.label) : `Configuration ${attempt.candidate_position + 1}`);
      }
    }
    if (!request.signal.aborted) result.value = {
      name: 'name' in run && typeof run.name === 'string' && run.name.trim() ? evaluationTitle(run.name) : 'Evaluation results',
      partialCost: partialCost(report.total_cost), stats: candidateStats(run, report), labels,
      agreement: run.questions.length > 0 && run.questions.every(q => 'reviewed_turn_count' in q.turns[0]!),
    };
  } catch { if (!request.signal.aborted) failed.value = true; }
}, { immediate: true });

function comparison(item: CandidateStats, agreement: boolean) {
  const matched = item.report.matched;
  let score = '—';
  if (matched?.scored) {
    score = item.planned !== null && matched.scored < item.planned
      ? `${matched.passed}/${matched.scored} passed (${matched.scored}/${item.planned} scored)`
      : `${formatRatio(matched.passed / matched.scored)} (${matched.passed}/${matched.scored})`;
  } else if (!matched && !agreement) {
    score = formatRatio(item.accuracy);
  }
  return [
    { label: agreement ? 'Agreement' : 'Pass rate', value: score },
    ...(agreement ? [
      { label: 'False passes', value: matched?.scored ? matched.false_passes ?? '—' : '—' },
      { label: 'False failures', value: matched?.scored ? matched.false_failures ?? '—' : '—' },
    ] : []),
    { label: 'Cost per attempt', value: formatUsd(item.costPerAttempt) },
    { label: 'Avg. time', value: formatSeconds(item.latencyMean) },
  ];
}

const rows = computed(() => {
  const run = result.value;
  return run?.stats.map(item => ({
    id: item.id,
    label: run.labels.get(item.position),
    model: item.modelId ? formatModelName(item.modelId) : null,
    metrics: comparison(item, run.agreement),
  })) ?? [];
});
</script>

<template>
  <AcornCard>
    <AcornContentSection>
      <AcornHeading slot="heading" size="lg"><h3>{{ result?.name ?? 'Evaluation results' }}</h3></AcornHeading>
      <AcornButton slot="actions" size="icon-sm" variant="ghost">
        <a :href="context.href(path)" aria-label="Open evaluation" title="Open evaluation" @click="context.navigate($event, path)">
          <AppIcon name="action.continue" data-acorn-button-icon="start" />
        </a>
      </AcornButton>
      <AcornStack v-if="failed" direction="inline" class="retry-row">
        <AcornText role="alert"><p>Couldn’t load results.</p></AcornText>
        <AcornButton size="sm" variant="secondary"><button type="button" @click="retry++">Retry</button></AcornButton>
      </AcornStack>
      <AcornLoadingIndicator v-else-if="!result" variant="spinner" aria-label="Loading results" />
      <AcornEmptyState v-else-if="!rows.length" :value="{ heading: 'No results yet.', headingLevel: 4 }" />
      <AcornStack v-else class="results" :class="{ agreement: result.agreement }">
        <AcornText v-if="summary" size="sm"><p>{{ summary }}</p></AcornText>
        <div class="wide">
          <AcornTable :density="result.agreement ? 'compact' : 'default'" row-dividers="all">
            <table aria-label="Evaluation results">
              <thead><tr>
                <th scope="col">Candidate</th>
                <th scope="col">Model</th>
                <th v-for="metric in rows[0]?.metrics" :key="metric.label" scope="col" data-acorn-table-numeric><div class="number">{{ metric.label }}</div></th>
              </tr></thead>
              <tbody>
                <tr v-for="row in rows" :key="row.id">
                  <th scope="row">{{ row.label }}</th>
                  <td>{{ row.model ?? '—' }}</td>
                  <td v-for="metric in row.metrics" :key="metric.label" data-acorn-table-numeric><div class="number">{{ metric.value }}</div></td>
                </tr>
              </tbody>
            </table>
          </AcornTable>
        </div>
        <div class="narrow">
          <AcornStack>
            <AcornStack v-for="row in rows" :key="row.id" class="candidate">
              <AcornHeading size="md"><h4>{{ row.label }}</h4></AcornHeading>
              <AcornText v-if="row.model" size="sm" tone="secondary"><span>{{ row.model }}</span></AcornText>
              <AcornInformationList separators="none">
                <dl><div v-for="metric in row.metrics" :key="metric.label"><dt>{{ metric.label }}</dt><dd><div class="number">{{ metric.value }}</div></dd></div></dl>
              </AcornInformationList>
            </AcornStack>
          </AcornStack>
        </div>
        <AcornText v-if="result.partialCost" size="sm"><p>Cost · {{ result.partialCost }}</p></AcornText>
      </AcornStack>
    </AcornContentSection>
  </AcornCard>
</template>

<style scoped>
.retry-row { --acorn-stack-gap: var(--acorn-space-sm); align-items: center; }
.results { container-type: inline-size; }
.number { text-align: end; }
.candidate { --acorn-stack-gap: var(--acorn-space-xs); overflow-wrap: anywhere; }
.narrow { display: none; }
@container (width < 36rem) {
  .wide { display: none; }
  .narrow { display: block; }
}
@container (width < 48rem) {
  .agreement .wide { display: none; }
  .agreement .narrow { display: block; }
}
</style>

<script setup lang="ts">
import { computed, shallowRef, watch } from 'vue';
import {
  AcornButton, AcornCard, AcornEmptyState, AcornContentSection, AcornHeading, AcornInformationList,
  AcornLoadingIndicator, AcornStack, AcornTable, AcornText,
} from '@es-agentflow/acorn-ui-vue';
import type { ChatQuestionSetContext } from '../../lib/chat-question-set';
import { baselinePosition, candidateStats, type CandidateStats } from '../../lib/evaluations/analysis';
import { createVisibilityAwarePoller } from '../../lib/query-cache';
import { runActive } from '../../lib/evaluations/state';
import { evaluationsPath } from '../../lib/evaluations/contracts';
import { formatModelName } from '../../lib/model-display';
import { partialCost, formatRatio, formatSeconds, formatUsd, displayLabel, evaluationTitle } from '../lab/evaluations/evaluation-format';
import AppIcon from '../AppIcon.vue';

const props = defineProps<{ runId: string; context: ChatQuestionSetContext; openInNewTab?: boolean }>();
const result = shallowRef<{ name: string; baseline: number; partialCost: string | null; stats: CandidateStats[]; labels: Map<number,string>; agreement: boolean }>();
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
    if (request.signal.aborted) return;
    if (props.openInNewTab && runActive(run)) {
      const poller = createVisibilityAwarePoller({ baseMs: 5000, onPoll: () => { retry.value++; } });
      cleanup(() => poller.stop());
      poller.start();
      return;
    }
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
      baseline: baselinePosition(run),
      partialCost: partialCost(report.total_cost), stats: candidateStats(run, report), labels,
      agreement: run.questions.length > 0 && run.questions.every(q => 'reviewed_turn_count' in q.turns[0]!),
    };
  } catch { if (!request.signal.aborted) failed.value = true; }
}, { immediate: true });

type Measure = { label: string; value: string | number; raw: number | null; unit: 'pp' | '%' | 'count' };

function change({ raw: base, unit }: Measure, value: number | null) {
  if (base === null || value === null || (unit === '%' && base === 0)) return '—';
  const difference = value - base;
  const delta = unit === '%' ? difference / base * 100 : unit === 'pp' ? difference * 100 : difference;
  const magnitude = Math.abs(delta).toLocaleString(undefined, { maximumFractionDigits: unit === 'pp' ? 1 : 0 });
  const sign = magnitude === '0' ? '' : delta < 0 ? '−' : '+';
  const suffix = { pp: ' pp', '%': '%', count: '' };
  return sign + magnitude + suffix[unit];
}

function comparison(item: CandidateStats, agreement: boolean): Measure[] {
  const matched = item.report.matched;
  const accuracy = matched?.scored ? matched.passed / matched.scored : matched || agreement ? null : item.accuracy;
  let score = formatRatio(accuracy);
  if (matched?.scored && item.planned !== null && matched.scored < item.planned) {
    score = `${matched.passed}/${matched.scored} passed (${matched.scored}/${item.planned} scored)`;
  } else if (matched?.scored && agreement) {
    score += ` (${matched.passed}/${matched.scored})`;
  }
  const metrics: Measure[] = [{ label: agreement ? 'Agreement' : 'Judged accuracy', value: score, raw: accuracy, unit: 'pp' }];
  if (agreement) {
    const count = (label: string, value?: number | null) => {
      const raw = matched?.scored ? value ?? null : null;
      metrics.push({ label, value: raw ?? '—', raw, unit: 'count' });
    };
    count('False passes', matched?.false_passes);
    count('False failures', matched?.false_failures);
  }
  metrics.push(
    { label: 'Cost per attempt', value: formatUsd(item.costPerAttempt), raw: item.costPerAttempt, unit: '%' },
    { label: 'Latency', value: formatSeconds(item.latencyMean), raw: item.latencyMean, unit: '%' },
  );
  return metrics;
}

const rows = computed(() => {
  const run = result.value;
  return run?.stats.map(item => ({
    id: item.id,
    position: item.position,
    label: run.labels.get(item.position),
    model: item.modelId ? formatModelName(item.modelId) : null,
    metrics: comparison(item, run.agreement),
  })) ?? [];
});
const pair = computed(() => {
  if (rows.value.length !== 2) return;
  const baseline = rows.value.find(row => row.position === result.value?.baseline);
  const candidate = rows.value.find(row => row !== baseline);
  if (!baseline || !candidate) return;
  return baseline.metrics.map((metric, index) => {
    const other = candidate.metrics[index]!;
    return { label: metric.label, baseline: metric.value, candidate: other.value,
      change: change(metric, other.raw) };
  });
});
const narrowRows = computed(() => {
  if (!pair.value) return rows.value;
  const metrics = pair.value;
  return (['baseline', 'candidate', 'change'] as const).map(key => ({
    id: key, label: displayLabel(key), model: null,
    metrics: metrics.map(metric => ({ label: metric.label, value: metric[key] })),
  }));
});
</script>

<template>
  <AcornCard>
    <AcornContentSection>
      <AcornHeading slot="heading" size="lg"><h3>{{ result?.name ?? 'Evaluation results' }}</h3></AcornHeading>
      <AcornButton slot="actions" size="icon-sm" variant="ghost">
        <a :href="context.href(path)" aria-label="Open evaluation" title="Open evaluation" :target="openInNewTab ? '_blank' : undefined"
          @click="!openInNewTab && context.navigate($event, path)">
          <AppIcon name="action.continue" data-acorn-button-icon="start" />
        </a>
      </AcornButton>
      <AcornStack v-if="failed" direction="inline" class="retry-row">
        <AcornText role="alert"><p>Couldn’t load results.</p></AcornText>
        <AcornButton size="sm" variant="secondary"><button type="button" @click="retry++">Retry</button></AcornButton>
      </AcornStack>
      <AcornLoadingIndicator v-else-if="!result" variant="spinner" aria-label="Loading results" />
      <AcornEmptyState v-else-if="!rows.length" :value="{ heading: 'No results yet.', headingLevel: 4 }" />
      <AcornStack v-else class="results" :class="{ agreement: result.agreement && !pair }">
        <AcornText v-if="summary && (!pair || !matched?.scored || matched.excluded)" size="sm"><p>{{ summary }}</p></AcornText>
        <div class="wide">
          <AcornTable :density="result.agreement ? 'compact' : 'default'" row-dividers="all">
            <table v-if="pair" aria-label="Evaluation results">
              <thead><tr>
                <th scope="col">Metric</th>
                <th scope="col" data-acorn-table-numeric><div class="number">Baseline</div></th>
                <th scope="col" data-acorn-table-numeric><div class="number">Candidate</div></th>
                <th scope="col" data-acorn-table-numeric><div class="number">Change</div></th>
              </tr></thead>
              <tbody>
                <tr v-for="metric in pair" :key="metric.label">
                  <th scope="row">{{ metric.label }}</th>
                  <td v-for="key in (['baseline', 'candidate', 'change'] as const)" :key="key" data-acorn-table-numeric><div class="number">{{ metric[key] }}</div></td>
                </tr>
              </tbody>
            </table>
            <table v-else aria-label="Evaluation results">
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
            <AcornStack v-for="row in narrowRows" :key="row.id" class="candidate">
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

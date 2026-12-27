<script setup lang="ts">
import { computed, shallowRef, watch } from 'vue';
import { AcornButton, AcornLoadingIndicator, AcornStack, AcornTable, AcornText } from '@es-agentflow/acorn-ui-vue';
import type { ChatQuestionSetContext } from '../../lib/chat-question-set';
import { usableMetric } from '../../lib/evaluations/analysis';
import { evaluationsPath, type CandidateReport } from '../../lib/evaluations/contracts';
import { formatModelName } from '../../lib/model-display';
import { partialCost, formatUsd, readable } from '../lab/evaluations/evaluation-format';

const props = defineProps<{ runId: string; context: ChatQuestionSetContext }>();
const result = shallowRef<{
  name: string;
  partialCost: string | null;
  candidates: CandidateReport[];
  labels: Map<number, string>;
  agreement: boolean;
}>();
const metric = computed(() => result.value?.agreement ? 'Agreement' : 'Matched passes');
const matched = computed(() => result.value?.candidates[0]?.matched);
const summary = computed(() => {
  const candidates = result.value?.candidates;
  if (!candidates || candidates.length < 2 || !matched.value) return;
  const { scored } = matched.value;
  if (!scored) return 'No attempts were scored for every configuration.';

  const scores: number[] = [];
  for (const candidate of candidates) {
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
const path = () => evaluationsPath + '?run=' + encodeURIComponent(props.runId);
watch(() => [props.runId, props.context.repository.key], async (_, _old, cleanup) => {
  const request = new AbortController();
  cleanup(() => request.abort());
  result.value = undefined;
  failed.value = false;
  try {
    const { repository } = props.context;
    const run = await repository.run(props.runId, request.signal);
    const report = await repository.report(run, request.signal);
    if (request.signal.aborted) return;

    const labels = new Map<number, string>();
    for (const attempt of run.questions[0]?.candidate_attempts ?? []) {
      const model = attempt.model_id ? formatModelName(attempt.model_id) : attempt.agent_id;
      labels.set(attempt.candidate_position, attempt.label ? readable(attempt.label) + ' · ' + model : model);
    }
    result.value = {
      partialCost: partialCost(report.total_cost),
      name: 'name' in run && typeof run.name === 'string' ? run.name : 'Evaluation results',
      candidates: report.candidates,
      labels,
      agreement: run.questions.every(q => 'reviewed_turn_count' in q.turns[0]!),
    };
  } catch { if (!request.signal.aborted) failed.value = true; }
}, { immediate: true });
</script>

<template>
  <AcornStack gap="sm">
    <AcornButton variant="secondary" alignment="content-start" size="sm">
      <a :href="context.href(path())" @click="context.navigate($event, path())">{{ result?.name ?? 'Open evaluation' }}</a>
    </AcornButton>
    <AcornText v-if="summary" size="sm"><p>{{ summary }}</p></AcornText>
    <AcornTable v-if="result" density="compact" row-dividers="header-only">
      <table aria-label="Evaluation results">
        <thead>
          <tr>
            <th scope="col">Candidate</th>
            <th scope="col" data-acorn-table-numeric>{{ metric }}</th>
            <template v-if="result.agreement">
              <th scope="col" data-acorn-table-numeric>False passes</th>
              <th scope="col" data-acorn-table-numeric>False failures</th>
            </template>
            <th scope="col" data-acorn-table-numeric>Cost per attempt</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in result.candidates" :key="row.candidate_position">
            <td>{{ result.labels.get(row.candidate_position) }}</td>
            <td data-acorn-table-numeric>{{ row.matched?.scored ? row.matched.passed + '/' + row.matched.scored : '—' }}</td>
            <template v-if="result.agreement">
              <td data-acorn-table-numeric>{{ row.matched?.scored ? row.matched.false_passes : '—' }}</td>
              <td data-acorn-table-numeric>{{ row.matched?.scored ? row.matched.false_failures : '—' }}</td>
            </template>
            <td data-acorn-table-numeric>{{ formatUsd(usableMetric(row.cost)) }}</td>
          </tr>
        </tbody>
      </table>
    </AcornTable>
    <AcornText v-if="matched?.scored && matched.excluded" size="sm">
      <p>Excluded {{ matched.excluded }} attempts without scores for every configuration.</p>
    </AcornText>
    <AcornText v-if="result?.partialCost" size="sm"><p>Cost · {{ result.partialCost }}</p></AcornText>
    <AcornText v-if="failed" size="sm"><p>Couldn’t load results.</p></AcornText>
    <AcornLoadingIndicator v-else-if="!result" variant="spinner" aria-label="Loading results" />
  </AcornStack>
</template>

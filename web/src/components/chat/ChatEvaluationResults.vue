<script setup lang="ts">
import { shallowRef, watch } from 'vue';
import { AcornButton, AcornDisclosure, AcornMarkdown, AcornLoadingIndicator, AcornStack, AcornTable, AcornText } from '@es-agentflow/acorn-ui-vue';
import type { ChatQuestionSetContext } from '../../lib/chat-question-set';
import { candidateStats, type CandidateStats } from '../../lib/evaluations/analysis';
import { evaluationsPath } from '../../lib/evaluations/contracts';
import { formatModelName } from '../../lib/model-display';
import { partialCost, formatUsd, readable } from '../lab/evaluations/evaluation-format';

const props = defineProps<{ runId: string; notes?: string; context: ChatQuestionSetContext }>();
const result = shallowRef<{ name: string; partialCost: string | null; stats: CandidateStats[]; labels: Map<number,string>; agreement: boolean }>();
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
    const labels = new Map<number,string>();
    for (const attempt of run.questions[0]?.candidate_attempts ?? []) {
      const model = attempt.model_id ? formatModelName(attempt.model_id) : attempt.agent_id;
      labels.set(attempt.candidate_position, attempt.label ? readable(attempt.label) + ' · ' + model : model);
    }
    if (!request.signal.aborted) result.value = {
      partialCost: partialCost(report.total_cost),
      name: 'name' in run && typeof run.name === 'string' ? run.name : 'Evaluation results', stats: candidateStats(run, report), labels,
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
    <AcornTable v-if="result" density="compact" row-dividers="header-only">
      <table aria-label="Evaluation results">
        <thead><tr><th scope="col">Candidate</th><th scope="col" data-acorn-table-numeric>{{ result.agreement ? 'Agreement' : 'Matched passes' }}</th><template v-if="result.agreement"><th scope="col" data-acorn-table-numeric>False passes</th><th scope="col" data-acorn-table-numeric>False failures</th></template><th scope="col" data-acorn-table-numeric>Cost per attempt</th></tr></thead>
        <tbody><tr v-for="row in result.stats" :key="row.position">
          <td>{{ result.labels.get(row.position) }}</td>
          <td data-acorn-table-numeric>{{ row.report.matched?.scored ? row.report.matched.passed + '/' + row.report.matched.scored : '—' }}</td>
          <template v-if="result.agreement">
            <td data-acorn-table-numeric>{{ row.report.matched?.scored ? row.report.matched.false_passes : '—' }}</td>
            <td data-acorn-table-numeric>{{ row.report.matched?.scored ? row.report.matched.false_failures : '—' }}</td>
          </template>
          <td data-acorn-table-numeric>{{ formatUsd(row.costPerAttempt) }}</td>
        </tr></tbody>
      </table>
    </AcornTable>
    <AcornText v-if="result?.stats[0]?.report.matched?.excluded" size="sm">
      <p>Excluded {{ result.stats[0].report.matched.excluded }} attempts without scores for every configuration.</p>
    </AcornText>
    <AcornText v-if="result?.partialCost" size="sm"><p>Cost · {{ result.partialCost }}</p></AcornText>
    <AcornText v-if="failed" size="sm"><p>Couldn’t load results.</p></AcornText>
    <AcornLoadingIndicator v-else-if="!result" variant="spinner" aria-label="Loading results" />
    <AcornDisclosure v-if="notes" label="Unverified agent notes">
      <AcornMarkdown :content="notes" :heading-level="4" />
    </AcornDisclosure>
  </AcornStack>
</template>

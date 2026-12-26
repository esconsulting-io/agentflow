<script setup lang="ts">
import { computed, inject, nextTick, onBeforeUnmount, ref, watchEffect } from "vue";
import { AcornButton, AcornInformationList, AcornMainContent, AcornMarkdown, AcornStack } from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import { latestAttempts } from "../../../lib/evaluations/analysis";
import { latestJudge } from "../../../lib/evaluations/state";
import { answerStoreKey } from "../../../lib/evaluations/answer-store";
import type { EvaluationsRepository, ReviewApi, Run } from "../../../lib/evaluations/contracts";
import LoadingStatus from "../../LoadingStatus.vue";
import EvaluationQuestion from "./EvaluationQuestion.vue";
import EvaluationHumanReview from "./EvaluationHumanReview.vue";

const props = defineProps<{ run: Run; repository: EvaluationsRepository; api: ReviewApi }>();
defineEmits<{ close: [] }>();
const store = inject(answerStoreKey)!;
const reviewed = ref<Set<string>>();
const failed = ref(false);
const heading = ref<HTMLElement>();
async function advance(id: string) {
  reviewed.value?.add(id);
  await nextTick();
  heading.value?.focus();
}
const complete = ref(false);
const controller = new AbortController();
onBeforeUnmount(() => controller.abort());
async function load() {
  failed.value = false;
  try {
    const { labels } = await props.api.list(props.run.id, controller.signal);
    reviewed.value = new Set(labels.map(label => label.judge_attempt_id));
  } catch { failed.value = true; }
}
void load();
const pending = computed(() => props.run.questions.flatMap(question =>
  latestAttempts(question.candidate_attempts).flatMap(attempt => {
    const judge = latestJudge(attempt);
    return judge?.human_review_available && !reviewed.value?.has(judge.id) ? [{ question, attempt, judge }] : [];
  })));
const current = computed(() => reviewed.value && pending.value[0]);
const entry = computed(() => current.value && props.run.answers_omitted ? store.get(current.value.question.id) : null);
const answer = computed(() => {
  const row = current.value;
  return row && (entry.value ? entry.value.answers?.attempts.find(a => a.id === row.attempt.id) : row.attempt)?.candidate_answer;
});
watchEffect(() => { if (current.value) complete.value = false; }, { flush: "sync" });
</script>
<template>
  <AcornMainContent variant="constrained">
    <AcornStack>
      <AcornHeading size="xl"><h1 ref="heading" tabindex="-1">Blind review</h1></AcornHeading>
      <AcornButton variant="secondary" size="sm"><button type="button" @click="$emit('close')">{{ reviewed && !current && !run.is_holdout ? 'View judge agreement' : 'Back to run details' }}</button></AcornButton>
      <AcornButton v-if="failed" variant="secondary" size="sm"><button type="button" @click="load">Retry loading reviews</button></AcornButton>
      <LoadingStatus v-else-if="!reviewed" message="Loading reviews…" />
      <AcornText v-else-if="!current" role="status"><p>No answers left to review.</p></AcornText>
      <AcornInformationList v-else :key="current.judge.id" layout="stacked" separators="none" value-width="full">
        <dl aria-label="Blind review">
          <EvaluationQuestion :question="current.question" :response="{ run, repository, attempt: current.attempt }" @complete="complete = $event" />
          <div v-if="current.question.turns.length === 1">
            <dt>Answer</dt>
            <dd>
              <AcornMarkdown v-if="answer" :content="answer" />
              <AcornButton v-else-if="entry?.state === 'error'" variant="secondary" size="sm"><button type="button" @click="entry.retry()">Retry loading answer</button></AcornButton>
              <LoadingStatus v-else-if="entry?.state === 'loading'" message="Loading answer…" />
              <AcornText v-else><p>No answer recorded.</p></AcornText>
            </dd>
          </div>
          <EvaluationHumanReview v-if="current.question.turns.length === 1 ? answer : complete" blind :api="api" :run="run.id" :judge="current.judge.id"
            @saved="advance(current.judge.id)" />
        </dl>
      </AcornInformationList>
    </AcornStack>
  </AcornMainContent>
</template>

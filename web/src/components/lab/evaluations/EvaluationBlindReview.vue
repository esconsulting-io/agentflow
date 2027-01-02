<script setup lang="ts">
import { computed, inject, nextTick, onBeforeUnmount, ref, watchEffect } from "vue";
import { AcornRadio, AcornRadioGroup, AcornButton, AcornInformationList, AcornMainContent, AcornStack } from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import { latestAttempts } from "../../../lib/evaluations/analysis";
import { latestJudge } from "../../../lib/evaluations/state";
import { answerStoreKey } from "../../../lib/evaluations/answer-store";
import type { AiLabels, EvaluationsRepository, ReviewApi, Run } from "../../../lib/evaluations/contracts";
import LoadingStatus from "../../LoadingStatus.vue";
import EvaluationResponse from "./EvaluationResponse.vue";
import EvaluationQuestion from "./EvaluationQuestion.vue";
import EvaluationHumanReview from "./EvaluationHumanReview.vue";

const props = defineProps<{ canPrepare: boolean; run: Run; repository: EvaluationsRepository; api: ReviewApi }>();
const emit = defineEmits<{ close: [tab: "questions" | "settings"]; improve: [id: string]; reserved: [] }>();
const source = ref<"human" | "ai">("human");
const labels: AiLabels = {};
const saving = ref(false);
const error = ref("");
async function finish(split: "development" | "holdout") {
  if (!props.api.prepare || saving.value) return;
  saving.value = true;
  error.value = "";
  try {
    const set = await props.api.prepare(props.run.id, split, controller.signal, labels);
    if (split === "holdout") emit("reserved");
    else emit("improve", set.id);
  } catch { error.value = "Couldn’t save the reviews. Try again."; }
  finally { saving.value = false; }
}
const store = inject(answerStoreKey)!;
const reviewed = ref<Set<string>>();
const failed = ref(false);
const heading = ref<HTMLElement>();
async function advance(id: string, verdict: "pass" | "fail") {
  if (source.value === "ai") labels[id] = verdict;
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
const showAgreement = computed(() => source.value === "human" && reviewed.value && !current.value && !props.run.is_holdout);
const entry = computed(() => current.value && props.run.answers_omitted ? store.get(current.value.question.id) : null);
const answer = computed(() => {
  const row = current.value;
  return row && (entry.value ? entry.value.answers?.attempts.find(a => a.id === row.attempt.id) : row.attempt)?.candidate_answer;
});
watchEffect(() => { if (current.value) complete.value = false; }, { flush: "sync" });
</script>
<template>
  <AcornMainContent width="constrained">
    <AcornStack>
      <AcornHeading size="xl"><h1 ref="heading" tabindex="-1">Review answers</h1></AcornHeading>
      <AcornButton variant="secondary" size="sm"><button type="button" @click="emit('close', showAgreement ? 'settings' : 'questions')">{{ showAgreement ? 'View judge agreement' : 'Back to questions' }}</button></AcornButton>
      <AcornRadioGroup v-if="canPrepare && api.prepare && current && !reviewed?.size" orientation="horizontal">
        <fieldset data-acorn-fieldset>
          <legend>Reviewer</legend>
          <div data-acorn-radio-options>
            <AcornRadio><label><input v-model="source" type="radio" name="reviewer" value="human">Human</label></AcornRadio>
            <AcornRadio><label><input v-model="source" type="radio" name="reviewer" value="ai">AI</label></AcornRadio>
          </div>
        </fieldset>
      </AcornRadioGroup>
      <AcornButton v-if="failed" variant="secondary" size="sm"><button type="button" @click="load">Retry loading reviews</button></AcornButton>
      <LoadingStatus v-else-if="!reviewed" message="Loading reviews…" />
      <template v-else-if="!current && source === 'ai'">
        <AcornText v-if="error" role="alert"><p>{{ error }}</p></AcornText>
        <AcornStack direction="inline" gap="sm">
          <AcornButton size="sm" variant="secondary"><button type="button" :disabled="saving" @click="finish('holdout')">Reserve reviews for testing</button></AcornButton>
          <AcornButton size="sm"><button type="button" :disabled="saving" @click="finish('development')">Improve judge</button></AcornButton>
        </AcornStack>
      </template>
      <AcornText v-else-if="!current" role="status"><p>No answers left to review.</p></AcornText>
      <AcornInformationList v-else :key="current.judge.id" layout="stacked" separators="none" value-width="full">
        <dl aria-label="Review answers">
          <EvaluationQuestion :question="current.question" :response="{ run, repository, attempt: current.attempt }" @complete="complete = $event" />
          <div v-if="current.question.turns.length === 1">
            <dt>Answer</dt>
            <dd>
              <EvaluationResponse v-if="answer" :answer="answer" :run="run" :repository="repository" :conversation-id="current.attempt.conversation_id" />
              <AcornButton v-else-if="entry?.state === 'error'" variant="secondary" size="sm"><button type="button" @click="entry.retry()">Retry loading answer</button></AcornButton>
              <LoadingStatus v-else-if="entry?.state === 'loading'" message="Loading answer…" />
              <AcornText v-else><p>No answer recorded.</p></AcornText>
            </dd>
          </div>
          <EvaluationHumanReview v-if="current.question.turns.length === 1 ? answer : complete" blind :collect="source === 'ai'" :api="api" :run="run.id" :judge="current.judge.id"
            @saved="advance(current.judge.id, $event)" />
        </dl>
      </AcornInformationList>
    </AcornStack>
  </AcornMainContent>
</template>

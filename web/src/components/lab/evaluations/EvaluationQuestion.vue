<script setup lang="ts">
import LoadingStatus from "../../LoadingStatus.vue";
import { ref, watch } from "vue";
import type { Attempt, EvaluationsRepository, Run } from "../../../lib/evaluations/contracts";
import { reviewedTurns, questionLabel } from "./evaluation-format";
import type { CaseInput } from "../../../lib/evaluations/contracts";
import { AcornMarkdown, AcornStack } from "@es-agentflow/acorn-ui-vue";
import { AcornText } from "../../AcornTypography";

const props = defineProps<{
  response?: { run: Run; repository: EvaluationsRepository; attempt: Attempt };
  question: Pick<CaseInput, "turns" | "eval_environment" | "tool_mocks">;
}>();
const emit = defineEmits<{ complete: [ready: boolean] }>();
const replies = ref<string[]>([]);
const failed = ref(false);
watch(() => props.response?.attempt.id, async (_, _old, cleanup) => {
  replies.value = [];
  failed.value = false;
  emit("complete", false);
  const context = props.response;
  if (!context || props.question.turns.length < 2) return;
  const request = new AbortController();
  cleanup(() => request.abort());
  try {
    const id = context.attempt.conversation_id;
    if (!id) throw new Error();
    const { entries } = await context.repository.conversation(context.run, id, request.signal);
    if (request.signal.aborted) return;
    const turns = entries.filter(entry => !entry.parentId && (entry.kind === "user" || entry.kind === "assistant"));
    if (turns.length !== props.question.turns.length * 2 ||
      turns.some((entry, index) => index % 2 ? entry.kind !== "assistant" || !entry.text : entry.kind !== "user")) throw new Error();
    replies.value = turns.filter(entry => entry.kind === "assistant").map(entry => entry.text);
    emit("complete", true);
  } catch {
    if (!request.signal.aborted) failed.value = true;
  }
}, { immediate: true });
</script>

<template>
  <template v-for="(turn, index) in question.turns" :key="index">
    <div>
      <dt><AcornText size="sm" tone="secondary"><span>{{ index ? `Follow-up ${index}` : 'Question' }}</span></AcornText></dt>
      <dd><AcornText size="md"><p class="recorded-question-text">{{ questionLabel(turn) }}</p></AcornText></dd>
    </div>
    <div v-if="response && question.turns.length > 1">
      <dt><AcornText size="sm" tone="secondary"><span>Answer</span></AcornText></dt>
      <dd>
        <AcornMarkdown v-if="replies[index]" :content="replies[index]!" />
        <AcornText v-else-if="failed" size="sm"><p>Couldn’t match this turn to a reply.</p></AcornText>
        <LoadingStatus v-else message="Loading answer…" />
      </dd>
    </div>
    <template v-for="(example, i) in reviewedTurns(turn)" :key="i">
      <div v-if="i">
        <dt><AcornText size="sm" tone="secondary"><span>Follow-up {{ i }}</span></AcornText></dt>
        <dd><AcornText size="md"><p class="recorded-question-text">{{ example.question }}</p></AcornText></dd>
      </div>
      <div v-for="(value, title) in { Answer: example.candidate_answer, 'Expected answer': example.expected_answer }" :key="title">
        <dt><AcornText size="sm" tone="secondary"><span>{{ title }}</span></AcornText></dt>
        <dd><AcornMarkdown :content="value || '—'" /></dd>
      </div>
    </template>
    <div>
      <dt><AcornText size="sm" tone="secondary"><span>{{ turn.reviewed_turn_count ? 'Reference verdict' : index ? `Expected answer for follow-up ${index}` : 'Expected answer' }}</span></AcornText></dt>
      <dd>
        <AcornStack gap="--acorn-space-xs">
          <AcornText size="md"><p class="recorded-question-text">{{ turn.expected_answer }}</p></AcornText>
          <AcornText v-if="turn.reviewer_type" size="sm" tone="secondary"><p>{{ turn.reviewer_type === 'ai' ? 'AI' : turn.reviewer_type === 'human' ? 'Human' : 'Programmatic' }} review {{ turn.review_split === "holdout" ? "(reserved for testing)" : "(development)" }}</p></AcornText>
          <AcornText v-if="turn.required_tool_calls?.length" size="sm" tone="secondary"><p>Required tools {{ turn.required_tool_calls.join(', ') }}</p></AcornText>
          <AcornText v-if="turn.forbidden_tool_calls?.length" size="sm" tone="secondary"><p>Forbidden tools {{ turn.forbidden_tool_calls.join(', ') }}</p></AcornText>
          <template v-if="!index">
            <AcornText v-if="question.eval_environment" size="sm" tone="secondary"><p>Recorded environment {{ question.eval_environment }}</p></AcornText>
            <AcornText v-if="question.tool_mocks?.length" size="sm" tone="secondary"><p>Recorded mocked tools {{ question.tool_mocks.map(mock => mock.tool_name).join(', ') }}</p></AcornText>
          </template>
        </AcornStack>
      </dd>
    </div>
  </template>
</template>

<style scoped>
.recorded-question-text { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; }
</style>

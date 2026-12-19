<script setup lang="ts">
import type { CaseInput } from "../../../lib/evaluations/contracts";
import { AcornStack } from "@esconsulting-io/acorn-ui-vue";
import { AcornText } from "../../AcornTypography";

defineProps<{
  question: Pick<CaseInput, "turns" | "eval_environment" | "tool_mocks">;
}>();
</script>

<template>
  <template v-for="(turn, index) in question.turns" :key="index">
    <div>
      <dt><AcornText size="sm" tone="secondary"><span>{{ index ? `Follow-up ${index}` : 'Question' }}</span></AcornText></dt>
      <dd><AcornText size="md"><p class="recorded-question-text">{{ turn.question }}</p></AcornText></dd>
    </div>
    <div>
      <dt><AcornText size="sm" tone="secondary"><span>{{ index ? `Expected answer for follow-up ${index}` : 'Expected answer' }}</span></AcornText></dt>
      <dd>
        <AcornStack gap="--acorn-space-xs">
          <AcornText size="md"><p class="recorded-question-text">{{ turn.expected_answer }}</p></AcornText>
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

<script setup lang="ts">
import { onBeforeUnmount, ref, shallowRef } from "vue";
import type { JudgeReview } from "@es-agentflow/sdk";
import { AcornButton, AcornStack } from "@es-agentflow/acorn-ui-vue";
import { AcornText } from "../../AcornTypography";
import type { ReviewApi } from "../../../lib/evaluations/contracts";
import EvaluationSelect from "./EvaluationSelect.vue";

const props = defineProps<{ api: ReviewApi; run: string; judge: string; blind?: boolean }>();
const emit = defineEmits<{ saved: [] }>();
const controller = new AbortController();
const { signal } = controller;
onBeforeUnmount(() => controller.abort());
const current = shallowRef<JudgeReview>();
const choice = ref("");
const editing = ref(!!props.blind);
const busy = ref(false);
const error = ref("");
async function load() {
  busy.value = true;
  error.value = "";
  try {
    const { labels } = await props.api.list(props.run, signal);
    current.value = labels.find(label => label.judge_attempt_id === props.judge);
    choice.value = current.value?.verdict ?? "";
    editing.value = true;
  } catch {
    error.value = "Couldn’t load this review.";
  } finally { busy.value = false; }
}
async function save() {
  const verdict = choice.value;
  if (busy.value || (verdict !== "pass" && verdict !== "fail")) return;
  busy.value = true;
  try {
    current.value = await props.api.save(props.run, props.judge, { verdict, expected_revision: current.value?.revision ?? 0 }, signal);
    editing.value = false;
    emit("saved");
  } catch {
    editing.value = !props.blind;
    error.value = "Couldn’t confirm the review. Reload before trying again.";
  } finally { busy.value = false; }
}
</script>
<template>
  <div>
    <dt>Human review</dt>
    <dd>
      <AcornStack gap="sm">
        <AcornText v-if="error" role="alert"><p>{{ error }}</p></AcornText>
        <template v-if="editing">
          <EvaluationSelect v-model="choice" label="Verdict" :disabled="busy" :choices="[{value:'',label:'Select verdict',disabled:true},{value:'pass',label:'Pass'},{value:'fail',label:'Fail'}]" />
          <div>
            <AcornButton v-if="!blind" size="sm" variant="ghost"><button type="button" :disabled="busy" @click="editing = false">Cancel</button></AcornButton>
            <AcornButton size="sm"><button type="button" :disabled="busy || !choice || choice === current?.verdict" @click="save">Save review</button></AcornButton>
          </div>
        </template>
        <template v-else>
          <AcornText v-if="current && !error"><span>{{ current.verdict === "pass" ? "Pass" : "Fail" }}</span></AcornText>
          <AcornButton variant="link" alignment="content-start" size="sm">
            <button type="button" :disabled="busy" @click="load">{{ error ? 'Reload review' : current ? 'Edit review' : 'Correct verdict' }}</button>
          </AcornButton>
        </template>
      </AcornStack>
    </dd>
  </div>
</template>

<script setup lang="ts">
import { onBeforeUnmount, ref, shallowRef, useId } from "vue";
import type { JudgeReview } from "@es-agentflow/sdk";
import { AcornButton, AcornRadio, AcornRadioGroup, AcornStack } from "@es-agentflow/acorn-ui-vue";
import { AcornText } from "../../AcornTypography";
import type { ReviewApi } from "../../../lib/evaluations/contracts";


const props = defineProps<{ api: ReviewApi; run: string; judge: string; blind?: boolean; collect?: boolean }>();
const emit = defineEmits<{ saved: [verdict: "pass" | "fail"] }>();
const controller = new AbortController();
const { signal } = controller;
onBeforeUnmount(() => controller.abort());
const current = shallowRef<JudgeReview>();
const group = useId();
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
  if (props.collect) return emit("saved", verdict);
  busy.value = true;
  try {
    current.value = await props.api.save(props.run, props.judge, { verdict, expected_revision: current.value?.revision ?? 0 }, signal);
    editing.value = false;
    emit("saved", verdict);
  } catch {
    editing.value = false;
    error.value = "Couldn’t confirm the save. Reload the review to check.";
  } finally { busy.value = false; }
}
</script>
<template>
  <div>
    <dt>{{ blind ? "Verdict" : "Human review" }}</dt>
    <dd>
      <AcornStack gap="sm">
        <AcornText v-if="error" role="alert"><p>{{ error }}</p></AcornText>
        <template v-if="editing">
          <AcornRadioGroup orientation="horizontal">
            <fieldset :disabled="busy">
              <legend class="sr-only">Verdict</legend>
              <div data-acorn-radio-options>
                <AcornRadio><label><input v-model="choice" :name="group" type="radio" value="pass">Pass</label></AcornRadio>
                <AcornRadio><label><input v-model="choice" :name="group" type="radio" value="fail">Fail</label></AcornRadio>
              </div>
            </fieldset>
          </AcornRadioGroup>
          <div>
            <AcornButton v-if="!blind" size="sm" variant="ghost"><button type="button" :disabled="busy" @click="editing = false">Cancel</button></AcornButton>
            <AcornButton size="sm"><button type="button" :disabled="busy || !choice || choice === current?.verdict" @click="save">{{ collect ? 'Next' : 'Save review' }}</button></AcornButton>
          </div>
        </template>
        <template v-else>
          <AcornText v-if="current && !error"><span>{{ current.verdict === "pass" ? "Pass" : "Fail" }}</span></AcornText>
          <AcornButton variant="link" alignment="content-start" size="sm">
            <button type="button" :disabled="busy" @click="load">{{ error ? 'Reload review' : current ? 'Edit review' : 'Review answer' }}</button>
          </AcornButton>
        </template>
      </AcornStack>
    </dd>
  </div>
</template>

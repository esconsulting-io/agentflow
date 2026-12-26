<script setup lang="ts">
import { onBeforeUnmount, shallowRef, ref } from "vue";
import type { RunJudgeCalibration } from "@es-agentflow/sdk";
import { AcornButton, AcornText } from "@es-agentflow/acorn-ui-vue";
import { formatModelName } from "../../../lib/model-display";
import type { ReviewApi, Run } from "../../../lib/evaluations/contracts";
import { formatRatio } from "./evaluation-format";
const props = defineProps<{ api: ReviewApi; run: Run; owner: boolean }>();
const result = shallowRef<RunJudgeCalibration & { can_reserve?: boolean }>();
const canImprove = ref(false);
const failed = ref(false);
const reserving = ref(false);
const saved = ref("");
const reserveError = ref("");
async function reserve() {
  if (!props.api.reserve || reserving.value) return;
  reserving.value = true;
  reserveError.value = "";
  try {
    saved.value = (await props.api.reserve(props.run.id, controller.signal)).name;
  } catch (error) {
    reserveError.value = error instanceof Error ? error.message : "Couldn’t save the holdout.";
  } finally {
    reserving.value = false;
  }
}
const controller = new AbortController();
onBeforeUnmount(() => controller.abort());
async function load() {
  failed.value = false;
  try {
    const { run, api } = props;
    const summary = await api.calibration(run.id, controller.signal);
    result.value = summary;
    canImprove.value = run.status === "completed" && !run.is_skill_preview && summary.groups.some(group => group.method === "model");
  }
  catch { failed.value = true; }
}
void load();
</script>
<template>
  <div v-if="failed">
    <dt>Judge agreement</dt>
    <dd><AcornButton variant="link" size="sm"><button type="button" @click="load">Retry loading agreement</button></AcornButton></dd>
  </div>
  <div v-if="result && !result.groups.length && !run.is_holdout">
    <dt>Judge calibration</dt>
    <dd>Choose Review answers blind in Run actions to compare your verdicts with the judge.</dd>
  </div>
  <div v-for="(group, index) in result?.groups" :key="index">
    <dt>Judge agreement · {{ group.method === 'model' ? formatModelName(group.model_id) : 'Tool requirements' }}<template v-if="result && result.groups.length > 1"> · {{ group.judge_contract_sha256.slice(0,8) }}</template></dt>
    <dd>
      <span>{{ formatRatio(group.agreement) }} · {{ group.count }} {{ group.count === 1 ? 'review' : 'reviews' }}</span>
      <div v-if="group.confusion_matrix.judge_pass_human_fail">Judge passed, human failed · {{ group.confusion_matrix.judge_pass_human_fail }}</div>
      <div v-if="group.confusion_matrix.judge_fail_human_pass">Judge failed, human passed · {{ group.confusion_matrix.judge_fail_human_pass }}</div>
    </dd>
  </div>
  <div v-if="saved || run.is_holdout">
    <dt>Holdout</dt><dd>{{ saved || "Excluded from improvement" }}</dd>
  </div>
  <div v-else-if="canImprove">
    <AcornButton variant="secondary" size="sm">
      <a :href="`/chat/conversations?layout=focused&judgeRun=${run.id}`">Improve judge in chat</a>
    </AcornButton>
    <AcornButton v-if="owner && api.reserve && result?.can_reserve" variant="ghost" size="sm" :loading="reserving">
      <button type="button" :disabled="reserving" @click="reserve">Save reviews as holdout</button>
    </AcornButton>
    <AcornText v-if="reserveError" size="sm"><p role="alert">{{ reserveError }}</p></AcornText>
  </div>
</template>

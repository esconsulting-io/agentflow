<script setup lang="ts">
import { onBeforeUnmount, shallowRef, ref } from "vue";
import type { RunJudgeCalibration } from "@es-agentflow/sdk";
import EvaluationConfirmation from "./EvaluationConfirmation.vue";
import { AcornButton, AcornText, AcornStack } from "@es-agentflow/acorn-ui-vue";
import { formatModelName } from "../../../lib/model-display";
import type { ReviewApi, Run } from "../../../lib/evaluations/contracts";
import { formatRatio, setTitle } from "./evaluation-format";
const props = defineProps<{ canPrepare: boolean; link: (path: string) => string; api: ReviewApi; run: Run; owner: boolean; busy: boolean }>();
const emit = defineEmits<{ blind: []; reserved: []; improve: [id: string] }>();
const confirming = ref(false);
const source = ref<HTMLElement | null>(null);
function requestHoldout(event: MouseEvent) { source.value = event.currentTarget as HTMLElement; confirming.value = true; }
const result = shallowRef<RunJudgeCalibration & { can_reserve?: boolean }>();
const canImprove = ref(false);
const failed = ref(false);
const reserving = ref(false);
const saved = ref("");
const reserveError = ref("");
async function reserve(split: "development" | "holdout" = "holdout") {
  confirming.value = false;
  if (!props.api.reserve || reserving.value || saved.value) return;
  reserving.value = true;
  reserveError.value = "";
  try {
    if (split === "development" && props.api.prepare) {
      const set = await props.api.prepare(props.run.id, split, controller.signal);
      emit("improve", set.id);
      return;
    }
    saved.value = setTitle(await props.api.reserve(props.run.id, controller.signal));
    emit("reserved");
  } catch (error) {
    reserveError.value = error instanceof Error ? error.message : "Couldn’t reserve these reviews for testing.";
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
    <dd><AcornButton variant="secondary" size="sm"><button type="button" :disabled="busy" @click="emit('blind')">Review answers blind</button></AcornButton></dd>
  </div>
  <div v-for="(group, index) in result?.groups" :key="index">
    <dt>Judge agreement<template v-if="result && (result.groups.length > 1 || group.method !== 'model' || group.model_id !== run.judge.model_id)"> ({{ group.method === 'model' ? formatModelName(group.model_id) : 'Tool requirements' }})</template><template v-if="result && result.groups.length > 1"> #{{ group.judge_contract_sha256.slice(0,8) }}</template></dt>
    <dd>
      <span>{{ formatRatio(group.agreement) }} across {{ group.count }} {{ group.count === 1 ? 'review' : 'reviews' }}</span>
      <div v-if="group.confusion_matrix.judge_pass_human_fail">False passes: {{ group.confusion_matrix.judge_pass_human_fail }}</div>
      <div v-if="group.confusion_matrix.judge_fail_human_pass">False failures: {{ group.confusion_matrix.judge_fail_human_pass }}</div>
      <template v-if="!saved && !run.is_holdout && canImprove && result && index === result.groups.length - 1">
        <AcornStack direction="inline" gap="--acorn-space-sm">
          <AcornButton v-if="canPrepare" variant="secondary" size="sm">
            <button type="button" :disabled="reserving || busy" @click="reserve('development')">Improve judge</button>
          </AcornButton>
          <AcornButton v-else variant="secondary" size="sm">
            <a :href="link(`/chat/conversations?layout=focused&judgeRun=${run.id}`)">Improve judge in chat</a>
          </AcornButton>
          <AcornButton v-if="owner && api.reserve && result?.can_reserve" variant="secondary" size="sm" :loading="reserving">
            <button type="button" :disabled="reserving || busy" @click="requestHoldout">Reserve reviews for testing</button>
          </AcornButton>
        </AcornStack>
        <EvaluationConfirmation :open="confirming" title="Reserve reviews for testing?"
          message="Save these verdicts for a separate judge test. The improver won’t see these reviews or the original question sets."
          confirm="Reserve reviews" cancel="Cancel" :source="source" @accept="reserve()" @dismiss="confirming = false" />
        <AcornText v-if="reserveError" size="sm"><p role="alert">{{ reserveError }}</p></AcornText>
      </template>
    </dd>
  </div>
  <div v-if="saved || run.is_holdout">
    <dt>Reserved for testing</dt><dd role="status">{{ saved || "Excluded from improvement" }}</dd>
  </div>
</template>

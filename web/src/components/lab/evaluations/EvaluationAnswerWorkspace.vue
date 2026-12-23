<script setup lang="ts">
import { computed, provide, ref, useId, watch } from "vue";
import { sectionWidthKey } from "../../../lib/workspace-navigation";
import { AcornBox, AcornSplitLayout } from "@es-agentflow/acorn-ui-vue";
import type { AcornSplitLayoutRef, SplitResizeDetail } from "@es-agentflow/acorn-ui-vue";
import DrawerCompanionPanel from "../../DrawerCompanionPanel.vue";
import type { EvaluationCompanionOptions } from "../../../lib/evaluations/workspace-companion";
import { settleToolsFocus, toolsActiveElement } from "../../../lib/tools-focus";

const props = defineProps<EvaluationCompanionOptions & {
  primaryLabel?: string;
  primaryMin?: number;
  resizable?: boolean;
  suppressOpenFocus?: boolean;
  headerControls?: boolean;
}>();
const emit = defineEmits<{ close: [] }>();
const panelId = useId();
const split = ref<AcornSplitLayoutRef | null>(null);
const panel = ref<InstanceType<typeof DrawerCompanionPanel> | null>(null);
const bounds = computed(() => ({ primaryMin: props.primaryMin ?? 400, companionMin: props.companionMin ?? 360 }));
const width = ref(0);
const short = ref(false);
const resizedPrimarySize = ref<number>();
const compact = computed(() => width.value <= bounds.value.primaryMin + bounds.value.companionMin);
const view = computed(() => props.title ? (compact.value || props.expanded ? "companion" : "split") : "primary");
const primarySize = computed(() => resizedPrimarySize.value ?? Math.round(width.value * (props.primaryFraction ?? 0.57)));
const bodyScroll = computed(() => props.expanded && short.value ? "panel" : props.companionScroll);

provide(sectionWidthKey, computed(() => {
  if (view.value === "primary") return width.value || undefined;
  if (view.value !== "split" || !props.stablePrimary) return undefined;
  return Math.max(bounds.value.primaryMin, Math.min(primarySize.value, width.value - 1 - bounds.value.companionMin));
}));

function resize(event: CustomEvent<SplitResizeDetail>) {
  if (event.detail.phase === "update") resizedPrimarySize.value = event.detail.primarySize;
}

watch(() => split.value?.element, (element, _, cleanup) => {
  if (!element) return;
  const measure = () => {
    const previous = compact.value;
    const active = document.activeElement;
    const focusInPrimary = active?.closest('[slot="primary"]')?.parentElement === element;
    const focusInCompanion = active?.closest('[slot="companion"]')?.parentElement === element;
    width.value = element.clientWidth;
    short.value = element.clientHeight < 420;
    if (compact.value === previous || !props.title || props.suppressOpenFocus) return;
    if (compact.value && focusInPrimary) panel.value?.focusHeading();
    if (!compact.value && focusInCompanion) {
      const focusKey = props.focusKey;
      void settleToolsFocus(toolsActiveElement(active), true, () =>
        view.value === "split" && props.focusKey === focusKey && split.value?.element === element);
    }
  };
  measure();
  const observer = new ResizeObserver(measure);
  observer.observe(element);
  cleanup(() => observer.disconnect());
}, { flush: "post" });

defineExpose({
  focusCompanion: () => panel.value?.focusHeading(),
  headerTargets: computed(() => panel.value?.headerTargets),
});
</script>

<template>
  <AcornSplitLayout ref="split" class="evaluation-answer-workspace" :view="view" :bounds="bounds"
    :primary-size="primarySize" :resizable="resizable ?? false" :primary-label="primaryLabel ?? 'Evaluation run'" :companion-label="companionLabel ?? 'Answer review'"
    @split-resize.stop="resize" @split-dismiss-request.stop="title && emit('close')">
    <template #primary>
      <slot />
    </template>
    <template #companion>
      <DrawerCompanionPanel ref="panel" :id="panelId" :open="Boolean(title)" :compact="compact"
        :title="title ?? 'Answer review'" :focus-key="focusKey" :close-label="closeLabel" :body-scroll="bodyScroll"
        :suppress-open-focus="suppressOpenFocus" :header-controls="headerControls"
        :return-label="returnLabel ?? 'Back to results'" :return-focus="returnFocus" @close="emit('close')">
        <template v-if="$slots.header" #header><slot name="header" /></template>
        <slot v-if="companionScroll === 'content'" name="answer" />
        <AcornBox v-else inset="md"><slot name="answer" /></AcornBox>
      </DrawerCompanionPanel>
    </template>
  </AcornSplitLayout>
</template>

<style scoped>
.evaluation-answer-workspace { min-block-size: 0; min-inline-size: 0; block-size: 100%; }
</style>

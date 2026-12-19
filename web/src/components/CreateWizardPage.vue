<script setup lang="ts">
import { AcornForm, AcornMainContent, AcornMainWorkArea, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import { computed, ref, useId, watch } from "vue";
import { AcornHeading } from "./AcornTypography";

const props = withDefaults(defineProps<{
  title: string;
  headingId?: string;
  landmark?: "embedded" | "standalone";
}>(), { landmark: "embedded" });

defineEmits<{ submit: [event: SubmitEvent] }>();

const generatedHeadingId = useId();
const headingId = computed(() => props.headingId ?? generatedHeadingId);
const heading = ref<HTMLElement | null>(null);
const railTarget = ref<HTMLElement | null>(null);
const railBesideForm = ref(false);
watch(railTarget, (target, _previous, cleanup) => {
  if (!target) {
    railBesideForm.value = false;
    return;
  }
  const measure = () => { railBesideForm.value = target.getClientRects().length > 0; };
  const observer = new ResizeObserver(measure);
  observer.observe(target);
  measure();
  cleanup(() => observer.disconnect());
}, { flush: "post" });
defineExpose({ focusHeading: () => heading.value?.focus({ preventScroll: true }) });
</script>

<template>
  <AcornMainWorkArea width="full" inset="none" class="wizard-workspace" variant="resource-detail" :landmark="landmark"
    :main-content-scroll="railBesideForm ? 'none' : 'auto'">
    <template #main-content>
      <div :class="{ 'wizard-layout': $slots.rail }">
        <AcornMainContent variant="narrow" class="wizard-body">
          <AcornStack class="settings-page-column settings-card-stack">
            <AcornHeading size="xl">
              <h1 :id="headingId" ref="heading" tabindex="-1">{{ title }}</h1>
            </AcornHeading>
            <AcornForm layout="horizontal" control-size="md" class="settings-editor-form">
              <form :aria-labelledby="headingId" @submit.prevent="$emit('submit', $event)">
                <AcornStack gap="--acorn-space-xl">
                  <slot />

                  <Teleport v-if="$slots.rail" :to="railTarget ?? 'body'" :disabled="!railBesideForm || !railTarget">
                    <slot name="rail" />
                  </Teleport>

                  <div v-if="$slots.actions" class="wizard-actions">
                    <slot name="actions" />
                  </div>
                </AcornStack>
              </form>
            </AcornForm>
          </AcornStack>
        </AcornMainContent>
        <div v-if="$slots.rail" ref="railTarget" class="wizard-rail" />
      </div>
    </template>
  </AcornMainWorkArea>
</template>

<style scoped>
.wizard-workspace {
  container: create-wizard / inline-size;
}

.wizard-rail {
  display: none;
}

@container create-wizard (min-width: 56rem) {
  .wizard-layout {
    display: grid;
    flex: 1;
    grid-template-columns: minmax(0, 1fr) minmax(16rem, 24%);
    grid-template-rows: minmax(0, 1fr);
    min-inline-size: 0;
    min-block-size: 0;
    overflow: hidden;
  }

  .wizard-layout > .wizard-body,
  .wizard-rail {
    min-inline-size: 0;
    min-block-size: 0;
    overflow: auto;
  }

  .wizard-rail {
    display: block;
    padding: var(--acorn-space-lg);
  }
}

.wizard-actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: var(--acorn-space-sm);
}
</style>

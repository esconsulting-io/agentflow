<script setup lang="ts">
import { AcornMainContent, AcornPanel, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import { ref } from 'vue';
import { AcornHeading } from './AcornTypography';

defineProps<{
  as?: 'main' | 'section';
  title: string;
  formTitle?: string;
  titleInContent?: boolean;
  headingId: string;
  dismissLabel: string;
}>();
defineEmits<{ close: [] }>();

const heading = ref<HTMLHeadingElement | null>(null);
defineExpose({ focusHeading: () => heading.value?.focus({ preventScroll: true }) });
</script>

<template>
  <component :is="as ?? 'main'" class="create-workspace" :class="{ 'create-workspace-with-preview': $slots.preview }"
    :aria-labelledby="headingId">
    <AcornPanel :label="title" dismiss-action="close" :dismiss-label="dismissLabel"
      :body-scroll="$slots.preview ? 'content' : 'panel'"
      @panel-dismiss-request="$emit('close')">
      <AcornHeading slot="header" size="sm">
        <h2 v-if="titleInContent" role="presentation">{{ title }}</h2>
        <component v-else :is="as === 'section' ? 'h2' : 'h1'" :id="headingId" ref="heading" tabindex="-1">{{ title }}</component>
      </AcornHeading>
      <AcornMainContent :variant="$slots.preview ? 'full-width' : 'narrow'">
        <div :class="{ 'create-workspace-split': $slots.preview }">
          <div :class="{ 'create-workspace-pane': $slots.preview }">
            <AcornStack class="create-workspace-column" gap="--acorn-space-md">
              <AcornHeading v-if="titleInContent" size="xl">
                <component :is="as === 'section' ? 'h2' : 'h1'" :id="headingId" ref="heading" tabindex="-1">{{ title }}</component>
              </AcornHeading>
              <AcornHeading v-if="formTitle" :size="titleInContent ? 'md' : 'xl'">
                <h2 :id="`${headingId}-form`">{{ formTitle }}</h2>
              </AcornHeading>
              <slot />
            </AcornStack>
          </div>
          <AcornPanel v-if="$slots.preview" class="create-workspace-preview" label="Preview" dismiss-action="none" body-scroll="content">
            <div class="create-workspace-pane">
              <div class="create-workspace-column">
                <slot name="preview" />
              </div>
            </div>
          </AcornPanel>
        </div>
      </AcornMainContent>
      <slot name="actions" />
    </AcornPanel>
  </component>
</template>

<style scoped>
.create-workspace {
  display: flex;
  flex: 1;
  min-inline-size: 0;
  min-block-size: 0;
  block-size: 100%;
}

.create-workspace-column {
  inline-size: min(100%, var(--app-create-form-max-inline-size));
  margin-inline: auto;
}

.create-workspace-with-preview {
  container: create-workspace / inline-size;
}

.create-workspace-split {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-block-size: 0;
  overflow: auto;
}

.create-workspace-pane {
  flex: none;
  min-inline-size: 0;
  padding: var(--acorn-space-md);
}

.create-workspace-preview {
  --app-surface-background: var(--acorn-app-subtle-background);

  block-size: auto;
  flex: none;
}

@container create-workspace (min-width: 56rem) {
  .create-workspace-split {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    grid-template-rows: minmax(0, 1fr);
    overflow: hidden;
  }

  .create-workspace-pane {
    flex: 1;
    min-block-size: 0;
    overflow: auto;
    padding: calc(var(--acorn-space-xl) + var(--acorn-space-lg)) var(--acorn-space-xl) var(--acorn-space-xl);
  }
}
</style>

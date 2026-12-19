<script setup lang="ts">
import { AcornContentPreview, AcornMarkdown } from '@esconsulting-io/acorn-ui-vue';

defineProps<{
  title: string;
  content: string;
  renderedMarkdown?: string;
  language: string;
  headingLevel: number;
  markdownTypography?: 'ui';
  hideTitle?: boolean;
}>();
</script>

<template>
  <AcornContentPreview class="file-content-preview" variant="header" :label="title" :source="content"
    :data-acorn-content-preview-hide-title="hideTitle ? '' : undefined"
    :source-language="language" expansion="host" expanded>
    <div v-if="language === 'markdown'" data-acorn-content-preview-rendered>
      <AcornMarkdown :typography="markdownTypography" :content="renderedMarkdown ?? content" :heading-level="headingLevel" />
    </div>
  </AcornContentPreview>
</template>

<style scoped>
.file-content-preview {
  --acorn-content-preview-background: var(--acorn-app-surface-background);
  --acorn-content-preview-foreground: var(--acorn-app-foreground);
}

.file-content-preview :deep([data-acorn-content-preview-expand-wrap]) { display: none; }
.file-content-preview :deep([data-acorn-content-preview-frame]:has([data-acorn-content-preview-copy][title='Copied']) > [role='status']) {
  position: absolute;
  inline-size: 1px;
  block-size: 1px;
  padding: 0;
  border: 0;
  overflow: hidden;
  clip-path: inset(50%);
  white-space: nowrap;
}
</style>

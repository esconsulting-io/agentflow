<script setup lang="ts">
import { computed, ref, watchEffect } from 'vue';
import { AcornCodeViewer, AcornInlineAlert, AcornReportCard } from '@esconsulting-io/acorn-ui-vue';
import { mountArtifactRendererPreview } from '@esconsulting-io/acorn-ui-elements';
import { parseArtifactRendererDraft, type ArtifactRendererDraft } from '@esconsulting-io/acorn-ui-core';
import { AcornHeading, AcornText } from '../AcornTypography';
import { artifactTypeSample } from '../../lib/artifact-type-samples';
import type { ArtifactTypeRecord } from '../../lib/artifacts';
import { isChatDatasetKind } from '../../lib/chat-artifact-data';
import { mountArtifactTypeSample } from '../../lib/mount-artifact-type-sample';

const props = defineProps<{ type: ArtifactTypeRecord }>();
const record = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);
const localExamples: Record<string, unknown> = {
  account_health: { account_name: 'Example account', overall_score: 82, overall_label: 'Good' },
  draft_agent_automation: { name: 'Example automation', active: false },
};
const data = computed(() => {
  const type = props.type;
  return record(type.example_data) ? type.example_data : type.example_content ??
    localExamples[type.name === 'automation' ? 'draft_agent_automation' : type.name];
});
const draft = computed<ArtifactRendererDraft | null>(() => {
  const { mdx_source, render_spec } = props.type;
  const example = JSON.stringify(data.value ?? {});
  if (typeof mdx_source === 'string') return { kind: 'a2mdx', definition: mdx_source, example };
  if (record(render_spec)) return { kind: 'legacy', definition: JSON.stringify(render_spec), example };
  return null;
});
const sample = computed(() => !draft.value && props.type.source === 'system'
  ? artifactTypeSample(props.type.name, props.type.id) : undefined);
const chartCardTitle = computed(() => {
  const example = sample.value?.ref;
  if (!example) return;
  const { type, title } = example;
  const datasetChart = isChatDatasetKind(type) && type !== 'table' && type !== 'metric';
  return type === 'chart' || type === 'sparkline' || datasetChart ? title : undefined;
});
const validation = computed(() => {
  if (!draft.value) return '';
  try {
    parseArtifactRendererDraft(draft.value);
    return '';
  } catch (error) {
    return error instanceof Error ? error.message : 'The artifact preview is invalid.';
  }
});

const renderer = ref<HTMLElement | null>(null);
watchEffect(onCleanup => {
  const container = renderer.value;
  if (!container) return;
  if (sample.value) {
    onCleanup(mountArtifactTypeSample(container, sample.value));
  } else if (draft.value && data.value != null && !validation.value) {
    const preview = mountArtifactRendererPreview(container, draft.value);
    onCleanup(() => preview.dispose());
  }
}, { flush: 'post' });
</script>

<template>
  <section aria-label="Artifact example" :data-preview-chrome="type.display_mode === 'inline' ? 'content' : 'panel'">
    <AcornText v-if="!sample && data == null" size="sm"><p>No example content is registered for this artifact type.</p></AcornText>
    <AcornInlineAlert v-else-if="validation" tone="critical" announcement="assertive">
      <div data-acorn-inline-alert-message><p>{{ validation }}</p></div>
    </AcornInlineAlert>
    <AcornReportCard v-else-if="chartCardTitle" variant="chart">
      <template #heading><AcornHeading size="sm"><h3>{{ chartCardTitle }}</h3></AcornHeading></template>
      <div ref="renderer" />
    </AcornReportCard>
    <div v-else-if="sample || draft" ref="renderer" />
    <AcornCodeViewer v-else :content="JSON.stringify(data, null, 2)" language="json" label="Artifact example data" wrap :show-copy="false" />
  </section>
</template>

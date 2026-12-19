<script setup lang="ts">
import { computed, nextTick, ref, watchEffect } from 'vue';
import { AcornBox, AcornButton, AcornPanel } from '@esconsulting-io/acorn-ui-vue';
import { createReportSession, mountReportWorkflow, renderIconSource } from '@esconsulting-io/acorn-ui-elements';
import { AcornHeading } from '../../src/components/AcornTypography';
import ArtifactTypePreview from '../../src/components/artifacts/ArtifactTypePreview.vue';
import { artifactTypeSample } from '../../src/lib/artifact-type-samples';
import { artifactLabel, type ArtifactTypeRecord } from '../../src/lib/artifacts';
import { chatArtifactIcon } from '../../src/lib/icons';
import { projectChatArtifact } from '../../src/lib/live-chat-workspace-view';

const props = defineProps<{ record: ArtifactTypeRecord }>();
const isOpen = ref(true);
const reopenButton = ref<HTMLButtonElement | null>(null);
const heading = ref<HTMLElement | null>(null);
const headingIcon = ref<HTMLElement | null>(null);
const reportHost = ref<HTMLElement | null>(null);

const artifact = computed(() => {
  const type = props.record;
  if (type.source !== 'system' || typeof type.mdx_source === 'string' || type.render_spec) return;
  const sample = artifactTypeSample(type.name, type.id);
  return sample ? projectChatArtifact(sample) : undefined;
});
const title = computed(() => artifact.value?.title ?? artifactLabel(props.record));
const panelWidth = computed(() => (artifact.value?.panelLayout?.maximumWidth ?? 640) + 'px');
const report = computed(() => {
  const value = artifact.value;
  return value?.status === 'ready' && value.body.kind === 'report' ? value.body : undefined;
});

watchEffect(() => {
  const target = headingIcon.value;
  if (target) target.replaceChildren(renderIconSource(artifact.value?.icon ?? chatArtifactIcon(props.record.name), target.ownerDocument));
}, { flush: 'post' });

watchEffect((onCleanup) => {
  const target = reportHost.value;
  const body = report.value;
  if (!target || !body) return;
  const session = createReportSession(body.value, body.host);
  const workflow = mountReportWorkflow(target, { session, exportPresentation: body.exportPresentation });
  onCleanup(() => {
    workflow.dispose();
    session.dispose();
  });
}, { flush: 'post' });

async function close(event: Event) {
  event.stopPropagation();
  isOpen.value = false;
  await nextTick();
  reopenButton.value?.focus({ preventScroll: true });
}
async function reopen() {
  isOpen.value = true;
  await nextTick();
  heading.value?.focus({ preventScroll: true });
}
</script>

<template>
  <AcornBox inset="md" class="artifact-panel-context">
    <AcornPanel v-if="isOpen" class="artifact-panel-preview" data-acorn-chat-artifact
      :style="{ '--artifact-preview-panel-width': panelWidth }" :label="title" body-scroll="panel"
      dismiss-action="close" dismiss-label="Close artifact preview" @panel-dismiss-request="close">
      <AcornHeading slot="header" size="sm">
        <h4 ref="heading" tabindex="-1">
          <span ref="headingIcon" class="acorn-chat-workflow__artifact-icon" data-acorn-heading-icon aria-hidden="true" />
          <span>{{ title }}</span>
        </h4>
      </AcornHeading>
      <hr data-acorn-renderer-divider aria-hidden="true">
      <AcornBox>
        <div v-if="report" ref="reportHost" />
        <ArtifactTypePreview v-else :type="record" />
      </AcornBox>
    </AcornPanel>
    <AcornButton v-else variant="secondary" size="sm">
      <button ref="reopenButton" type="button" @click="reopen">Open preview</button>
    </AcornButton>
  </AcornBox>
</template>

<style scoped>
.artifact-panel-context {
  /* stylelint-disable-next-line property-disallowed-list -- The preview stage represents the neutral area around the chat panel. */
  background: var(--acorn-app-subtle-background);
}
.artifact-panel-preview {
  --app-surface-background: var(--acorn-app-surface-background);
  box-sizing: border-box;
  block-size: auto;
  max-inline-size: var(--artifact-preview-panel-width);
  margin-inline-start: auto;
  /* stylelint-disable-next-line declaration-property-value-allowed-list -- The live split layout supplies the edge that this embedded sample needs. */
  border: 1px solid var(--acorn-app-border-color);
}
</style>

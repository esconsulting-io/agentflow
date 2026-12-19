<script setup lang="ts">
import { computed, nextTick, ref, watchEffect } from 'vue';
import { AcornBox, AcornPanel, AcornSplitLayout } from '@esconsulting-io/acorn-ui-vue';
import { createReportSession, mountReportWorkflow, renderIconSource } from '@esconsulting-io/acorn-ui-elements';
import type { ArtifactResultItemValue } from '@esconsulting-io/acorn-ui-elements';
import { AcornHeading } from '../AcornTypography';
import ArtifactTypePreview from './ArtifactTypePreview.vue';
import NativeChatItem from '../chat/NativeChatItem.vue';
import { artifactTypeSample } from '../../lib/artifact-type-samples';
import { artifactLabel, type ArtifactTypeRecord } from '../../lib/artifacts';
import { chatArtifactIcon } from '../../lib/icons';
import { projectChatArtifact } from '../../lib/live-chat-workspace-view';

const props = defineProps<{ record: ArtifactTypeRecord }>();
const emit = defineEmits<{ dismiss: [] }>();
const isOpen = ref(true);
const resultItemHost = ref<HTMLElement | null>(null);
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
const icon = computed(() => artifact.value?.icon ?? chatArtifactIcon(props.record.name));
const panelWidth = computed(() => (artifact.value?.panelLayout?.maximumWidth ?? 640) + 'px');
const isPanel = computed(() => props.record.display_mode === 'panel');
const showPanel = computed(() => isPanel.value && isOpen.value);
const result = computed<ArtifactResultItemValue>(() => {
  const id = artifact.value?.id ?? props.record.id;
  return {
    id, artifactId: id, type: props.record.name, label: title.value, icon: icon.value,
    summary: '', presentation: 'inline', state: 'ready',
    actions: [{ id: 'open-artifact', label: 'Open ' + title.value }],
  };
});
const report = computed(() => {
  const value = artifact.value;
  return value?.status === 'ready' && value.body.kind === 'report' ? value.body : undefined;
});

watchEffect(() => {
  const target = headingIcon.value;
  if (target) target.replaceChildren(renderIconSource(icon.value, target.ownerDocument));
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

async function close() {
  isOpen.value = false;
  await nextTick();
  resultItemHost.value?.querySelector<HTMLButtonElement>('button')?.focus({ preventScroll: true });
}
function dismiss() {
  if (showPanel.value) void close();
  else emit('dismiss');
}

async function reopen(event: CustomEvent<{ actionId: string }>) {
  if (event.detail.actionId !== 'open-artifact') return;
  isOpen.value = true;
  await nextTick();
  heading.value?.focus({ preventScroll: true });
}
</script>

<template>
  <AcornSplitLayout view="companion" :resizable="false" companion-label="Artifact preview workspace" @split-dismiss-request.stop="dismiss"
    class="artifact-preview-context" :class="{ 'artifact-preview-context--panel': showPanel }"
    :style="{ '--artifact-preview-panel-width': panelWidth }">
    <template #companion>
      <div class="artifact-preview-body">
        <AcornPanel v-if="showPanel" class="artifact-panel-preview" data-acorn-chat-artifact
          :label="title" body-scroll="panel" dismiss-action="close" dismiss-label="Close artifact preview" @panel-dismiss-request.stop="close">
          <AcornHeading slot="header" size="sm">
            <h4 ref="heading" tabindex="-1">
              <span ref="headingIcon" class="acorn-chat-workflow__artifact-icon" data-acorn-heading-icon aria-hidden="true" />
              <span>{{ title }}</span>
            </h4>
          </AcornHeading>
          <hr data-acorn-renderer-divider aria-hidden="true">
          <AcornBox>
            <section v-if="report" aria-label="Artifact example" data-preview-chrome="panel">
              <div ref="reportHost" />
            </section>
            <ArtifactTypePreview v-else :type="record" />
          </AcornBox>
        </AcornPanel>
        <div v-else-if="!isPanel" class="artifact-inline-preview">
          <ArtifactTypePreview :type="record" />
        </div>
        <div v-else ref="resultItemHost" class="artifact-preview-item">
          <NativeChatItem kind="artifact-result-item" :value="result" @action="reopen" />
        </div>
      </div>
    </template>
  </AcornSplitLayout>
</template>

<style scoped>
.artifact-preview-context {
  --acorn-split-layout-expanded-inset: var(--acorn-space-md);
  --acorn-split-layout-expanded-background: var(--acorn-app-subtle-background);
  --acorn-split-layout-border-color: transparent;

  flex: 1;
  block-size: auto;
  min-block-size: 9rem;
}
.artifact-preview-context--panel {
  --acorn-split-layout-expanded-inset: var(--acorn-space-md) max(var(--acorn-space-md), (100% - var(--artifact-preview-panel-width)) / 2);
  --acorn-split-layout-border-color: var(--acorn-app-border-color);
}
.artifact-preview-body {
  display: flex;
  flex-direction: column;
  align-items: center;
  overflow: auto;
}
.artifact-preview-context--panel .artifact-preview-body { overflow: hidden; }
.artifact-preview-item {
  inline-size: min(100%, 600px);
  margin-block: auto;
}
.artifact-inline-preview {
  flex: none;
  inline-size: 100%;
  max-inline-size: 40rem;
  margin-block: auto;
}
.artifact-panel-preview {
  --app-surface-background: var(--acorn-app-surface-background);
  box-sizing: border-box;
  block-size: auto;
  flex: 1;
}
</style>

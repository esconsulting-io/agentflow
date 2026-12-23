<script setup lang="ts">
import { AcornFilePreview, AcornInlineAlert } from '@es-agentflow/acorn-ui-vue';
import type { FilePreviewState } from '@es-agentflow/acorn-ui-vue';
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watchPostEffect } from 'vue';
import { chatImagePreviewMime, chatPdfAssetsUrl } from '../../lib/chat-file-preview-kind';
import { createOfficeAttachmentReader, officeAttachmentPreviewMaxBytes, readOfficeAttachment } from '../../lib/chat-office-attachment-preview';
import { FilesSessionChangedError, workspaceFilePreviewKind } from '../../lib/workspace-files';
import type { WorkspaceFileDetail, WorkspaceFilesRepository } from '../../lib/workspace-files';
import FileContentPreview from '../FileContentPreview.vue';

const props = defineProps<{ detail: WorkspaceFileDetail; repository: WorkspaceFilesRepository }>();
const emit = defineEmits<{ 'session-ended': [] }>();
const kind = computed(() => workspaceFilePreviewKind(props.detail.file));
const showText = computed(() => kind.value === 'text' || (!kind.value && Boolean(props.detail.text)));
const language = computed(() => {
  const { name, type } = props.detail.file;
  if (kind.value !== 'text') return 'plaintext';
  const mediaType = type.split(';', 1)[0]?.trim().toLowerCase();
  const extension = /\.([^.]+)$/.exec(name)?.[1]?.toLowerCase()
    ?? mediaType?.replace(/^(?:[a-z]+\/(?:x-)?|\.)/u, '');
  if (extension === 'md' || extension === 'markdown') return 'markdown';
  if (/^[cm]?js$/.test(extension)) return 'javascript';
  if (/^[cm]?ts$/.test(extension)) return 'typescript';
  if (extension === 'htm') return 'html';
  if (extension === 'py') return 'python';
  if (extension === 'sh') return 'bash';
  return extension || 'plaintext';
});
const nativePreview = shallowRef<FilePreviewState>();
const officeContent = ref<HTMLElement | null>(null);
const officeReader = shallowRef<HTMLElement>();
const lifetime = new AbortController();
let loading = false;

async function loadOriginal() {
  const { signal } = lifetime;
  const format = kind.value;
  if (format === 'text' || showText.value || loading || signal.aborted) return;
  const file = props.detail.file;
  const identity = { id: file.id, key: file.id, name: file.name };
  const unsupported: FilePreviewState = {
    status: 'unsupported', file: identity,
    message: !format && file.processing === 'processing'
      ? 'This file is still processing. Export the original file to open it.'
      : 'Export the original file to open it.',
  };
  if (!format || (format !== 'image' && format !== 'pdf' && file.size > officeAttachmentPreviewMaxBytes)) {
    nativePreview.value = unsupported;
    return;
  }

  loading = true;
  nativePreview.value = { status: 'loading', file: identity };
  try {
    const bytes = await props.repository.download(file, signal);
    if (signal.aborted) return;
    if (format === 'image') {
      const type = file.type.trim();
      const mime = chatImagePreviewMime(file.name) ?? (type.includes('/') ? chatImagePreviewMime('', type) : chatImagePreviewMime(type));
      const image = new Blob([new Uint8Array(bytes).buffer], { type: mime });
      nativePreview.value = { status: 'ready', file: identity, kind: 'image', source: image, alt: file.name };
    } else if (format === 'pdf') {
      nativePreview.value = { status: 'ready', file: identity, kind: 'pdf', source: bytes };
    } else {
      const blob = new Blob([new Uint8Array(bytes).buffer]);
      const preview = await readOfficeAttachment(format, blob, signal);
      if (signal.aborted) return;
      officeReader.value = preview ? createOfficeAttachmentReader(document, identity, preview) ?? undefined : undefined;
      nativePreview.value = officeReader.value
        ? { status: 'ready', file: identity, kind: 'content' }
        : { ...unsupported, message: 'Couldn’t preview this file. Export it to open it.' };
    }
  } catch (error) {
    if (signal.aborted) return;
    if (error instanceof FilesSessionChangedError) emit('session-ended');
    else nativePreview.value = { status: 'error', file: identity, message: 'Couldn’t load this file preview.', retryAvailable: true };
  } finally {
    loading = false;
  }
}

watchPostEffect(() => {
  if (officeContent.value && officeReader.value) officeContent.value.replaceChildren(officeReader.value);
});
onMounted(loadOriginal);
onBeforeUnmount(() => lifetime.abort());
</script>

<template>
  <template v-if="showText">
    <AcornInlineAlert v-if="!detail.text" :tone="detail.file.processing === 'processing' ? 'info' : 'warning'" announcement="polite"><div data-acorn-inline-alert-message>{{ detail.file.processing === 'processing' ? 'This file is still processing.' : detail.file.error || 'No extracted content is available.' }}</div></AcornInlineAlert>
    <template v-else>
      <AcornInlineAlert v-if="detail.file.truncated" tone="info" announcement="polite"><div data-acorn-inline-alert-message>This preview is truncated. Export the original file for its complete contents.</div></AcornInlineAlert>
      <FileContentPreview :title="kind === 'text' ? detail.file.name : 'Extracted content'"
        :content="detail.text" :language="language" :heading-level="4" />
    </template>
  </template>
  <AcornFilePreview v-else :preview="nativePreview" :pdf-assets-url="kind === 'pdf' ? chatPdfAssetsUrl : null" @file-preview-retry-request="loadOriginal">
    <div ref="officeContent" data-acorn-file-preview-content></div>
  </AcornFilePreview>
</template>

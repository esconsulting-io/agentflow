<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch, shallowRef, watchPostEffect } from 'vue';
import { AcornBox, AcornButton, AcornDialog, AcornFileUpload, AcornHeading, AcornFileThumbnail, AcornForm, AcornFormField, AcornInlineAlert, AcornInput, AcornStack, AcornText, AcornRichTextEditor, AcornTooltip, AcornLoadingIndicator } from '@es-agentflow/acorn-ui-vue';
import { mountDocumentReader, type EmailAttachmentEdit } from '../../integration/dist/conversation.js';
import { workspaceFileSize } from '../lib/workspace-files';
import AppIcon from '../components/AppIcon.vue';
import EmailRecipients from './EmailRecipients.vue';
import { emailHtml, splitRecipients, validRecipient } from './email-content';
import DraftHeader from './DraftHeader.vue';

const labels = { to: 'To', cc: 'Cc', bcc: 'Bcc', subject: 'Subject' };
type Fields = Record<keyof typeof labels | 'body', string>;
const recipientKeys = ['to','cc','bcc'] as const;
type Addresses = Record<typeof recipientKeys[number], string>;
export type PendingEmail = { original: Fields; editor: Fields; pending: Addresses; added: File[]; removed: Set<number>; source: string };
const props = defineProps<{
  drafts: Map<string, PendingEmail>;
  draftKey: string;
  policy?: (signal: AbortSignal) => Promise<{ maxBytes: number; maxCount: number }>;
  headerStatus?: HTMLElement;
  headerActions?: HTMLElement;
  loadFile?: (id: string, signal: AbortSignal) => Promise<Blob>;
  saveEmailDraft?: (changes: Partial<Fields>, signal: AbortSignal, files?: EmailAttachmentEdit) => Promise<void>;
  signal: AbortSignal;
  title: string;
  sent: boolean;
  draft: {
    to?: string | string[] | null;
    cc?: string | string[] | null;
    bcc?: string | string[] | null;
    subject: string;
    body: string;
    reply_to_email_id?: string | null;
    reply_all?: boolean;
    attachments?: { file_id?: string | null; size?: number | null; name: string; content_type?: string | null; type?: string | null }[] | null;
  };
}>();

const addresses = (value: string | string[] | null | undefined) => Array.isArray(value) ? value.join(', ') : value ?? '';
const fields = computed(() => ({
  to: addresses(props.draft.to), cc: addresses(props.draft.cc), bcc: addresses(props.draft.bcc),
  subject: props.draft.subject, body: props.draft.body,
}));
const clipped = ref(false);
watchPostEffect(cleanup => {
  const title = props.headerStatus?.parentElement?.querySelector('h3');
  if (!title) return;
  const observer = new ResizeObserver(() => { clipped.value = title.scrollWidth > title.clientWidth; });
  observer.observe(title);
  cleanup(() => observer.disconnect());
});
const rows = computed(() => Object.entries(labels).flatMap(([key, label]) => {
  const value = fields.value[key as keyof typeof labels];
  return value && (key !== 'subject' || value !== props.title || clipped.value) ? [{label, value}] : [];
}));
const editor = ref<Fields>();
let saveRevision: typeof props.saveEmailDraft;
const original = shallowRef<Fields>();
const pending = ref<Addresses>({ to: '', cc: '', bcc: '' });
const visible = ref({to:true, cc:false, bcc:false});
const editable = computed(() => !!props.saveEmailDraft && !props.sent);
const invalid = computed(() => recipientKeys.some(key => splitRecipients(editor.value?.[key] ?? '').some(a => !validRecipient(a))));
const typing = computed(() => Object.values(pending.value).some(Boolean));
const source = computed(() => JSON.stringify(props.draft));
const baseline = ref(source.value);
const copied = ref(false);
const saved = ref(false);
const activeField = ref<keyof typeof labels>();
function leaveRow(event: FocusEvent, key: keyof Addresses) {
  if (activeField.value === key && event.relatedTarget && !(event.currentTarget as HTMLElement).contains(event.relatedTarget as Node)) {
    activeField.value = undefined;
  }
}
async function activate(key: keyof typeof labels) {
  activeField.value = key;
  if (key !== 'subject') visible.value[key] = true;
  await nextTick();
  form.value?.querySelector<HTMLInputElement>('[data-field="' + key + '"] input')?.focus();
}
const html = computed(() => emailHtml(editor.value?.body ?? props.draft.body));
let copyTimer: number;
async function copyBody() {
  const doc = new DOMParser().parseFromString(html.value, 'text/html');
  for (const el of doc.querySelectorAll('p,li,br,div,h1,h2,h3,blockquote')) el.after('\n');
  const text = (doc.body.textContent ?? '').replace(/\u00a0/g, ' ').trimEnd();
  try {
    if (window.ClipboardItem) {
      await navigator.clipboard.write([new ClipboardItem({
        'text/plain': new Blob([text], {type:'text/plain'}), 'text/html': new Blob([html.value], {type:'text/html'}),
      })]);
    } else await navigator.clipboard.writeText(text);
    copied.value = true;
    clearTimeout(copyTimer);
    copyTimer = window.setTimeout(() => { copied.value = false; }, 1600);
  } catch { error.value = 'Couldn’t copy the message. Check clipboard permissions.'; }
}
const form = ref<HTMLFormElement>();
const busy = ref(false);
const error = ref('');
const removed = ref(new Set<number>());
const added = shallowRef<File[]>([]);
const dirty = computed(() => !!(added.value.length || removed.value.size || Object.keys(changes.value).length));
const attachments = computed(() => {
  const saved = (props.draft.attachments ?? []).flatMap((item, index) => {
    if (removed.value.has(index)) return [];
    const id = item.file_id;
    const load = props.loadFile;
    return [{
      index, id: id ?? String(index), name: item.name, size: item.size, mimeType: item.content_type ?? item.type,
      read: id && load ? (signal: AbortSignal) => load(id, signal) : undefined,
    }];
  });
  return [...saved, ...added.value.map((file, index) => ({
    index, id: 'local-' + index, name: file.name, size: file.size, mimeType: file.type,
    read: async () => file, local: true,
  }))];
});
type Attachment = typeof attachments.value[number];
function thumbnail(file: Attachment) {
  return { id: file.id, name: file.name, mimeType: file.mimeType ?? undefined, metadata: file.size == null ? undefined : workspaceFileSize(file.size) };
}
const preview = shallowRef<Attachment>();
const reader = ref<HTMLElement>();
const actions = ref<HTMLElement>();
watchPostEffect(cleanup => {
  const file = preview.value;
  if (!file || !reader.value || !actions.value) return;
  cleanup(mountDocumentReader(reader.value, actions.value, {
    id: file.id, key: file.id, name: file.name, mimeType: file.mimeType ?? undefined,
  }, { read: file.read, variant: 'full', previewCsv: /\.csv$/i.test(file.name) }));
});
const checking = ref(false);
function receive(event: ClipboardEvent | DragEvent) {
  const transfer = 'clipboardData' in event ? event.clipboardData : event.dataTransfer;
  if (!transfer?.files.length || !editor.value) return;
  event.preventDefault();
  event.stopPropagation();
  void attach(Array.from(transfer.files));
}
async function attach(files: readonly File[]) {
  if (checking.value || busy.value || !files.length) return;
  checking.value = true;
  const current = editor.value;
  try {
    const limits = await props.policy?.(props.signal);
    if (!current || current !== editor.value) return;
    if (limits && attachments.value.length + files.length > limits.maxCount) {
      error.value = 'Attach up to ' + limits.maxCount + ' files.'; return;
    }
    if (limits && files.some(file => file.size > limits.maxBytes)) {
      error.value = 'Each attachment must be ' + workspaceFileSize(limits.maxBytes) + ' or smaller.'; return;
    }
  } catch {
    error.value = 'Couldn’t check the attachment limits. Try again.'; return;
  } finally { checking.value = false; }
  error.value = '';
  const selected = [...added.value];
  for (const file of files) {
    if (selected.some(other => other.name === file.name && other.size === file.size && other.lastModified === file.lastModified)) {
      error.value = 'This file is already selected.';
      continue;
    }
    selected.push(file);
  }
  added.value = selected;
}
function remove(file: Attachment) {
  if ('local' in file) added.value = added.value.filter((_, index) => index !== file.index);
  else removed.value.add(file.index);
  error.value = '';
}

const changes = computed(() => {
  const patch: Partial<Fields> = {};
  if (editor.value && original.value) for (const key of Object.keys(original.value) as (keyof Fields)[]) {
    if (editor.value[key] !== original.value[key]) patch[key] = editor.value[key];
  }
  return patch;
});

function loadDraft() {
  const prior = props.drafts.get(props.draftKey);
  baseline.value = prior?.source ?? source.value;
  original.value = prior?.original ?? fields.value;
  saveRevision = props.saveEmailDraft;
  editor.value = prior?.editor ?? { ...original.value };
  if (prior) {
    pending.value = prior.pending;
    added.value = prior.added;
    removed.value = prior.removed;
  }
  visible.value = {to:true, cc:!!(editor.value.cc || pending.value.cc), bcc:!!(editor.value.bcc || pending.value.bcc)};
}
function reloadDraft() {
  props.drafts.delete(props.draftKey);
  added.value = [];
  removed.value = new Set();
  pending.value = { to:'', cc:'', bcc:'' };
  activeField.value = undefined;
  editor.value = undefined;
  error.value = '';
  if (editable.value) loadDraft();
}
const conflict = computed(() => !!editor.value && !busy.value && source.value !== baseline.value);
async function save() {
  if (!saveRevision || !props.saveEmailDraft || busy.value || checking.value || invalid.value || typing.value || !dirty.value || conflict.value) return;
  busy.value = true;
  error.value = '';
  const submitted = { ...editor.value! };
  try {
    const files = removed.value.size || added.value.length ? {
      keep: (props.draft.attachments ?? []).flatMap((_, index) => removed.value.has(index) ? [] : [index]),
      add: added.value,
    } : undefined;
    await saveRevision(changes.value, props.signal, files);
    props.drafts.delete(props.draftKey);
    original.value = submitted;
    added.value = [];
    removed.value = new Set();
    saved.value = true;
    if (JSON.stringify(fields.value) === JSON.stringify(submitted)) {
      saveRevision = props.saveEmailDraft;
      baseline.value = source.value;
    }
  } catch (cause) {
    error.value = cause instanceof RangeError ? cause.message : 'Couldn’t save the draft. Your edits are still here. Check for a newer version before retrying.';
  } finally {
    busy.value = false;
  }
}
watch(() => props.saveEmailDraft, revision => {
  if (!revision || props.sent) { editor.value = undefined; return; }
  if (!editor.value) { loadDraft(); return; }
  if ((dirty.value || typing.value) && source.value !== baseline.value &&
      JSON.stringify(fields.value) !== JSON.stringify(original.value)) return;
  saveRevision = revision;
  baseline.value = source.value;
  if (!dirty.value && !typing.value) loadDraft();
});
if (editable.value) loadDraft();
watchPostEffect(cleanup => {
  if (!editor.value || !(dirty.value || typing.value)) return;
  const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = true; };
  window.addEventListener('beforeunload', warn);
  cleanup(() => window.removeEventListener('beforeunload', warn));
  if (!editable.value || busy.value || checking.value || invalid.value || typing.value || error.value || conflict.value) return;
  void changes.value;
  void attachments.value;
  const timer = window.setTimeout(save, 1000);
  cleanup(() => clearTimeout(timer));
});
onBeforeUnmount(() => {
  clearTimeout(copyTimer);
  if (editor.value && original.value && (dirty.value || typing.value)) {
    props.drafts.set(props.draftKey, {editor:editor.value, original:original.value, pending:pending.value,
      source:baseline.value, added:added.value, removed:removed.value});
  } else props.drafts.delete(props.draftKey);
});
</script>

<template>
  <AcornStack class="email" @paste.capture="receive" @drop.capture="receive" @dragover="editor && $event.dataTransfer?.types.includes('Files') && $event.preventDefault()">
    <DraftHeader :header-status="headerStatus" :header-actions="headerActions" :name="title" resource="an email"
      :status="sent ? 'Sent' : 'Draft'" :editable="editable" :busy="busy" :editing="!!editor">
      <AcornLoadingIndicator v-if="busy" variant="spinner" aria-label="Saving draft" />
      <AcornText v-else-if="saved && !dirty && !typing" tone="secondary" size="sm"><span role="status">Saved</span></AcornText>
      <AcornTooltip>
        <AcornButton variant="ghost" size="icon-sm"><button type="button" :aria-label="copied ? 'Copied' : 'Copy message'" @click="copyBody">
          <AppIcon :name="copied ? 'status.success' : 'action.copy'" data-acorn-button-icon="start" />
        </button></AcornButton><template #content>{{ copied ? 'Copied' : 'Copy message' }}</template>
      </AcornTooltip>
    </DraftHeader>
    <AcornInlineAlert v-if="conflict || error" tone="danger" announcement="assertive">
      <div data-acorn-inline-alert-message>{{ conflict ? 'The draft changed. Copy your edits before reloading.' : error }}</div>
    </AcornInlineAlert>
    <AcornButton v-if="conflict" variant="secondary" size="sm"><button type="button" @click="reloadDraft">Reload draft</button></AcornButton>
    <AcornButton v-else-if="error && dirty" variant="secondary" size="sm"><button type="button" @click="save">Retry save</button></AcornButton>
    <AcornForm v-if="editor" layout="vertical" control-size="sm">
      <form ref="form" @submit.prevent>
        <AcornStack class="editor">
          <AcornStack class="fields">
          <AcornText v-if="draft.reply_to_email_id" tone="secondary"><span>{{ draft.reply_all ? 'Reply all' : 'Reply' }}</span></AcornText>
          <template v-for="key in recipientKeys" :key="key">
            <AcornStack v-if="visible[key]" direction="inline" class="address" :data-field="key" @focusout="leaveRow($event, key)">
              <AcornText tone="secondary"><span>{{ labels[key] }}</span></AcornText>
              <AcornButton v-if="activeField !== key && editor[key] && !pending[key] && splitRecipients(editor[key]).every(validRecipient)" variant="ghost" size="sm" alignment="content-start" class="value">
                <button type="button" :aria-label="'Edit ' + labels[key]" @click="activate(key)">{{ editor[key] }}</button>
              </AcornButton>
              <EmailRecipients v-else v-model="editor[key]" v-model:pending="pending[key]" :label="labels[key]" />
              <template v-if="key === 'to'">
                <AcornButton v-if="!visible.cc" variant="ghost" size="sm"><button type="button" @click="activate('cc')">Cc</button></AcornButton>
                <AcornButton v-if="!visible.bcc" variant="ghost" size="sm"><button type="button" @click="activate('bcc')">Bcc</button></AcornButton>
              </template>
            </AcornStack>
          </template>
          <AcornText v-if="invalid" size="sm" tone="secondary"><span role="alert">Check the highlighted addresses.</span></AcornText>
          <AcornStack v-if="activeField !== 'subject'" direction="inline" class="address">
            <AcornText tone="secondary"><span>Subject</span></AcornText>
            <AcornButton variant="ghost" size="sm" alignment="content-start" class="value">
              <button type="button" aria-label="Edit subject" @click="activate('subject')">{{ editor.subject || 'Add subject' }}</button>
            </AcornButton>
          </AcornStack>
          </AcornStack>
          <AcornInput v-if="activeField === 'subject'" data-field="subject"><AcornFormField label="Subject"><input v-model="editor.subject" name="subject" /></AcornFormField></AcornInput>
          <AcornRichTextEditor label="Message" :value="html" placeholder="Write a message" @focusin="activeField = undefined"
            @rich-text-editor-input="editor.body = $event.detail.value" @rich-text-editor-error="error = $event.detail.message" />
        </AcornStack>
      </form>
    </AcornForm>
    <template v-else>
      <AcornStack v-if="rows.length || draft.reply_to_email_id" class="fields" :class="{ 'with-subject': rows.some(row => row.label === 'Subject') }">
        <AcornStack v-for="row in rows" :key="row.label" direction="inline" class="recipient">
          <AcornText tone="secondary"><span>{{ row.label }}</span></AcornText>
          <AcornText><span>{{ row.value }}</span></AcornText>
        </AcornStack>
        <AcornText v-if="draft.reply_to_email_id" tone="secondary"><span>{{ draft.reply_all ? 'Reply all' : 'Reply' }}</span></AcornText>
      </AcornStack>
      <AcornText><div class="message" v-html="html" /></AcornText>
    </template>
    <AcornStack v-if="editor || attachments.length" class="fields">
      <div v-for="file in attachments" :key="file.id" class="acorn-chat-attachment-row">
        <AcornButton v-if="file.read" variant="ghost" size="lg">
          <button class="chat-preview-file" type="button" :aria-label="'Preview ' + file.name" aria-haspopup="dialog" @click="preview = file">
            <AcornFileThumbnail presentation="list" :file="thumbnail(file)" />
          </button>
        </AcornButton>
        <AcornFileThumbnail v-else presentation="list" :file="thumbnail(file)" />
        <AcornButton v-if="editor" variant="ghost" size="icon-sm">
          <button type="button" :aria-label="'Remove ' + file.name" :disabled="busy" @click="remove(file)"><AppIcon name="action.close" data-acorn-button-icon="start" /></button>
        </AcornButton>
      </div>
      <AcornFileUpload v-if="editor" variant="button" label="Attach files" @file-upload-select-request="attach($event.detail.files)">
        <input type="file" data-acorn-file-upload-input aria-label="Attach files" multiple :disabled="busy || checking" />
      </AcornFileUpload>
    </AcornStack>
    <AcornDialog v-if="preview" open controlled @dialog-open-change="!$event.detail.open && (preview = undefined)">
      <section data-acorn-dialog-content>
        <header>
          <AcornHeading size="sm"><h2 data-acorn-dialog-title>{{ preview.name }}</h2></AcornHeading>
          <AcornStack direction="inline" class="tools">
            <span ref="actions" />
            <AcornButton variant="ghost" size="icon-sm"><button type="button" data-acorn-dialog-close aria-label="Close preview" @click="preview = undefined"><AppIcon name="action.close" data-acorn-button-icon="start" /></button></AcornButton>
          </AcornStack>
        </header>
        <div data-acorn-dialog-body><AcornBox><div ref="reader" /></AcornBox></div>
      </section>
    </AcornDialog>
  </AcornStack>
</template>

<style scoped>
.acorn-chat-attachment-row {
  display: flex;
  align-items: center;
  min-inline-size: 0;
  --acorn-state-hover: transparent;
}
.acorn-chat-attachment-row > :first-child { flex: 1; min-inline-size: 0; }
.chat-preview-file { justify-content: flex-start; text-align: start; }
.email { overflow-wrap: anywhere; --acorn-stack-gap: var(--acorn-space-6); }
.editor { --acorn-stack-gap: var(--acorn-space-4); }
.fields { --acorn-stack-gap: var(--acorn-space-2); }
.recipient { flex-wrap: nowrap; }
.recipient > :first-child { min-inline-size: 3ch; }
.tools { flex-wrap: nowrap; align-items: center; --acorn-stack-gap: var(--acorn-space-1); }
.value { display: grid; flex: 1; min-inline-size: 0; }

.address { flex-wrap: nowrap; align-items: center; --acorn-stack-gap: var(--acorn-space-1); }
.with-subject .recipient > :first-child, .address > :first-child { min-inline-size: 6ch; }
.message { white-space: pre-wrap; }
.message :deep(p) { margin: 0; }
</style>

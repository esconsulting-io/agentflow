<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef, watch, watchEffect } from 'vue';
import { AcornButton, AcornInlineAlert, AcornLoadingIndicator, AcornStack, AcornText } from '@esconsulting-io/acorn-ui-vue';
import EvaluationSetEditor from '../lab/evaluations/EvaluationSetEditor.vue';
import { EvaluationQuestionSetError, evaluationsPath, type QuestionSet, type SetInput } from '../../lib/evaluations/contracts';
import type { ChatRepository } from '../../lib/live-chat';
import { retryRead } from '../../lib/read-recovery';
import { findRecoveredQuestionSet, questionSetCreateKey, questionSetDigest, readQuestionSetSaveReceipt, type ChatQuestionSetContext, type QuestionSetSaveReceipt } from '../../lib/chat-question-set';
import { sameQuestionSetContent } from '../../lib/evaluations/state';

const props = defineProps<{
  repository: ChatQuestionSetContext['repository'];
  chatLinks: NonNullable<ChatRepository['questionSets']>;
  conversationId: string;
  artifactId: string;
  saveScope?: string;
  draft: SetInput;
  panelTargets: { name: HTMLElement; actions: HTMLElement };
  href: (path: string) => string;
  navigate: (event: MouseEvent, path: string) => void;
}>();
const emit = defineEmits<{ titleChange: [title: string] }>();
const editor = ref<InstanceType<typeof EvaluationSetEditor> | null>(null);
const saved = shallowRef<QuestionSet>();
const pendingLink = shallowRef<QuestionSet>();
const canSave = ref(false);
const loading = ref(false);
const readError = ref('');
const readRetryable = ref(true);
const linking = ref(false);
const linkError = ref(false);
const unknownSave = ref(false);
const checkingSave = ref(false);
const checkNotice = ref('');
const recovered = shallowRef<QuestionSet>();
const lifetime = new AbortController();
onBeforeUnmount(() => lifetime.abort());

const listPath = evaluationsPath + '?tab=sets';
const savedPath = computed(() => listPath + '&set=' + encodeURIComponent((saved.value ?? pendingLink.value)?.id ?? ''));
const previewSet = computed(() => saved.value ?? pendingLink.value ?? recovered.value);
const showDraft = computed(() => !previewSet.value && !loading.value && !readError.value);
const showSavedLink = computed(() => Boolean(saved.value || pendingLink.value));
watch(previewSet, set => emit('titleChange', set?.name ?? 'Create new question set'));
watchEffect(() => {
  props.panelTargets.name.hidden = !showDraft.value;
  props.panelTargets.actions.hidden = !(showSavedLink.value || (showDraft.value && canSave.value));
});
const receiptKey = props.saveScope && 'agentflow:question-set:' + JSON.stringify([props.saveScope, props.conversationId, props.artifactId]);
let receiptInMemory: QuestionSetSaveReceipt | undefined;
let receiptStorageAvailable = Boolean(receiptKey);

function pendingReceipt() {
  try {
    if (receiptStorageAvailable && receiptKey) return readQuestionSetSaveReceipt(localStorage.getItem(receiptKey));
  } catch { receiptStorageAvailable = false; }
  return receiptInMemory;
}

function retainReceipt(value?: QuestionSetSaveReceipt) {
  receiptInMemory = value;
  try {
    if (receiptStorageAvailable && receiptKey) {
      if (!value) localStorage.removeItem(receiptKey);
      else localStorage.setItem(receiptKey, JSON.stringify(value));
    }
  } catch { receiptStorageAvailable = false; }
}

function checkCatalog() {
  window.open(props.href(listPath), '_blank', 'noopener');
}

async function checkSave() {
  if (checkingSave.value || linking.value) return;
  const receipt = pendingReceipt();
  if (receipt?.phase !== 'unconfirmed' || !receipt.digest) { checkCatalog(); return; }
  checkingSave.value = true;
  checkNotice.value = '';
  recovered.value = undefined;
  try {
    const link = await props.chatLinks.readLink(props.conversationId, props.artifactId, lifetime.signal);
    if (link.setId) {
      saved.value = await props.repository.questionSet(link.setId, lifetime.signal);
      retainReceipt();
      return;
    }
    if (!link.canSave) {
      checkNotice.value = 'Only the chat owner can recover this save.';
      return;
    }
    recovered.value = await findRecoveredQuestionSet(props.repository, receipt, lifetime.signal);
    if (!recovered.value) checkNotice.value = 'Couldn’t identify a single matching set. Check again or open the question-set list.';
  } catch {
    if (!lifetime.signal.aborted) checkNotice.value = 'Couldn’t check the saved state. Try checking again.';
  } finally {
    checkingSave.value = false;
  }
}

async function load() {
  loading.value = true;
  readError.value = '';
  readRetryable.value = true;
  try {
    const link = await retryRead(signal => props.chatLinks.readLink(props.conversationId, props.artifactId, signal), lifetime.signal);
    const receipt = pendingReceipt();
    if (link.setId) {
      saved.value = await retryRead(signal => props.repository.questionSet(link.setId!, signal), lifetime.signal);
      retainReceipt();
    } else if (link.canSave && receipt?.phase === 'unconfirmed') {
      unknownSave.value = true;
    } else if (link.canSave && receipt?.phase === 'saved') {
      pendingLink.value = await retryRead(signal => props.repository.questionSet(receipt.setId, signal), lifetime.signal);
      linkError.value = true;
    } else canSave.value = link.canSave;
  } catch (cause) {
    if (lifetime.signal.aborted) return;
    readRetryable.value = !(cause instanceof EvaluationQuestionSetError && ['missing', 'access'].includes(cause.reason));
    readError.value = readRetryable.value ? 'Couldn’t load the saved state of this question set.'
      : 'This question set is no longer available in Evaluations.';
  } finally {
    loading.value = false;
  }
}
void load();

async function linkSaved(set: QuestionSet) {
  retainReceipt({ phase: 'saved', setId: set.id });
  pendingLink.value = set;
  linking.value = true;
  linkError.value = false;
  try {
    await props.chatLinks.saveLink(props.conversationId, props.artifactId, set.id, lifetime.signal);
    if (lifetime.signal.aborted) return;
    saved.value = set;
    pendingLink.value = undefined;
    retainReceipt();
  } catch {
    if (!lifetime.signal.aborted) linkError.value = true;
  } finally {
    linking.value = false;
  }
}

async function createDraft(input: SetInput, signal: AbortSignal) {
  async function create() {
    const link = await props.chatLinks.readLink(props.conversationId, props.artifactId, signal);
    if (!link.canSave) throw new EvaluationQuestionSetError('access');
    if (link.setId) {
      const existing = await props.repository.questionSet(link.setId, signal);
      if (!sameQuestionSetContent(input, existing)) throw new EvaluationQuestionSetError('conflict', existing.id);
      saved.value = existing;
      return existing;
    }
    const pending = pendingReceipt();
    if (pending?.phase === 'unconfirmed') throw new EvaluationQuestionSetError('unconfirmed', pending.setId);
    if (pending?.phase === 'saved') {
      const confirmed = await props.repository.questionSet(pending.setId, signal);
      if (!sameQuestionSetContent(input, confirmed)) throw new EvaluationQuestionSetError('conflict', confirmed.id);
      await linkSaved(confirmed);
      return confirmed;
    }
    const [digest, idempotencyKey] = await Promise.all([
      questionSetDigest(input), questionSetCreateKey(props.conversationId, props.artifactId),
    ]);
    signal.throwIfAborted();
    const receipt = { phase: 'unconfirmed', digest, startedAt: Date.now() } as const;
    retainReceipt(receipt);
    let set: QuestionSet;
    try {
      set = await props.repository.saveSet(null, input, signal, { idempotencyKey });
    } catch (cause) {
      if (cause instanceof EvaluationQuestionSetError && cause.reason === 'unconfirmed') retainReceipt({ ...receipt, setId: cause.setId });
      else if (!signal.aborted) retainReceipt();
      throw cause;
    }
    await linkSaved(set);
    return set;
  }
  return receiptKey && navigator.locks ? navigator.locks.request(receiptKey, { signal }, create) : create();
}

function onSaved(set: QuestionSet) {
  if (saved.value?.id === set.id || pendingLink.value?.id === set.id || linking.value) return;
  if (receiptKey && navigator.locks) void navigator.locks.request(receiptKey, () => {
    if (!lifetime.signal.aborted) return linkSaved(set);
  });
  else void linkSaved(set);
}

async function confirmRecovered() {
  const receipt = pendingReceipt();
  const setId = recovered.value?.id;
  if (checkingSave.value || linking.value || receipt?.phase !== 'unconfirmed' || !setId) return;
  checkingSave.value = true;
  try {
    const current = await findRecoveredQuestionSet(props.repository, { ...receipt, setId }, lifetime.signal);
    if (current) onSaved(current);
    else {
      recovered.value = undefined;
      checkNotice.value = 'The matching set changed. Check the saved state again.';
    }
  } catch {
    if (lifetime.signal.aborted) return;
    recovered.value = undefined;
    checkNotice.value = 'Couldn’t verify the matching set. Check the saved state again.';
  } finally {
    checkingSave.value = false;
  }
}

const requiresLeaveGuard = computed(() => linking.value || Boolean(editor.value?.requiresLeaveGuard));
function requestLeave(proceed: () => void) {
  if (linking.value) return;
  if (editor.value?.requiresLeaveGuard) editor.value.requestLeave(proceed);
  else proceed();
}
defineExpose({ requiresLeaveGuard, requestLeave });
</script>

<template>
  <AcornStack class="chat-question-set-content">
    <AcornText v-if="saved || pendingLink" size="sm" role="status"><p>Saved to Evaluations · Question sets</p></AcornText>
    <AcornText v-else size="sm"><p>Saves to Evaluations</p></AcornText>
    <AcornText v-if="loading || linking" size="sm" role="status">
      <AcornLoadingIndicator variant="spinner" aria-hidden="true" />
      <p>{{ linking ? 'Linking the saved question set to this chat…' : 'Checking question set status…' }}</p>
    </AcornText>
    <AcornInlineAlert v-if="readError" tone="warning">
      <div data-acorn-inline-alert-message><p>{{ readError }}</p></div>
      <div v-if="readRetryable" data-acorn-inline-alert-actions><AcornButton size="sm" variant="secondary"><button type="button" @click="load">Try again</button></AcornButton></div>
    </AcornInlineAlert>
    <AcornInlineAlert v-if="unknownSave && !previewSet && !checkNotice" tone="warning">
      <div data-acorn-inline-alert-message><p>Couldn’t confirm the save. Check whether the set was created.</p></div>
      <div data-acorn-inline-alert-actions>
        <AcornButton size="sm" variant="secondary" :loading="checkingSave"><button type="button" :disabled="checkingSave" @click="checkSave">Check saved state</button></AcornButton>
      </div>
    </AcornInlineAlert>
    <AcornInlineAlert v-if="recovered && !saved && !pendingLink" tone="info">
      <div data-acorn-inline-alert-message><p>Found “{{ recovered.name }}” in Evaluations.</p></div>
      <div data-acorn-inline-alert-actions>
        <AcornButton size="sm" variant="secondary" :loading="checkingSave"><button type="button" :disabled="checkingSave" @click="confirmRecovered">Link saved question set</button></AcornButton>
      </div>
    </AcornInlineAlert>
    <AcornInlineAlert v-if="checkNotice && !previewSet" tone="warning">
      <div data-acorn-inline-alert-message><p>{{ checkNotice }}</p></div>
      <div data-acorn-inline-alert-actions>
        <AcornButton size="sm" variant="secondary" :loading="checkingSave"><button type="button" :disabled="checkingSave" @click="checkSave">Check again</button></AcornButton>
        <AcornButton size="sm" variant="secondary"><button type="button" @click="checkCatalog">Check question-set list</button></AcornButton>
      </div>
    </AcornInlineAlert>
    <AcornInlineAlert v-if="linkError && pendingLink" tone="warning">
      <div data-acorn-inline-alert-message><p>The question set was saved. This chat couldn’t link to it.</p></div>
      <div data-acorn-inline-alert-actions><AcornButton size="sm" variant="secondary"><button type="button" @click="linkSaved(pendingLink)">Retry link</button></AcornButton></div>
    </AcornInlineAlert>
    <template v-if="previewSet">
      <Teleport v-if="showSavedLink" :to="panelTargets.actions">
        <AcornButton size="sm" variant="secondary"><a :href="href(savedPath)" @click="navigate($event, savedPath)">Open in Evaluations</a></AcornButton>
      </Teleport>
      <EvaluationSetEditor :key="previewSet.id" :repository="repository" :set="previewSet" :editable="false" />
    </template>
    <template v-else-if="showDraft">
      <AcornText v-if="!canSave && !unknownSave" size="sm"><p>The chat owner can save this draft.</p></AcornText>
      <AcornText v-else-if="editor?.dirty" size="sm" role="status"><p>Unsaved changes</p></AcornText>
      <EvaluationSetEditor ref="editor" :repository="repository" :set="null" :initial-draft="draft" :editable="canSave" :create-draft="createDraft" :panel-targets="panelTargets"
        @saved="onSaved" @reloaded="onSaved" @check-catalog="checkSave" />
    </template>
  </AcornStack>
</template>

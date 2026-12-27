<script setup lang="ts">
import { computed, nextTick, ref, watch, watchEffect } from 'vue';
import { AcornButton, AcornForm, AcornFormField, AcornInlineAlert, AcornStack, AcornText, AcornTextArea } from '@es-agentflow/acorn-ui-vue';
import { mountArtifactRendererPreview } from '@es-agentflow/acorn-ui-elements';
import type { ArtifactRendererDraftSession } from '@es-agentflow/acorn-ui-core';
import type { ChatArtifactRendererContext } from '@es-agentflow/acorn-ui-agentflow';
import { artifactDraftContent, artifactObject } from '../lib/artifact-drafts';
import DraftHeader from './DraftHeader.vue';

const props = defineProps<Pick<ChatArtifactRendererContext, 'headerStatus' | 'headerActions' | 'reviewRendererDraft'> & {
  name: string; content: Record<string,unknown>; state?: Readonly<Record<string,unknown>>;
  signal?: AbortSignal; session?: ArtifactRendererDraftSession; blocked?: boolean;
}>();
const emit = defineEmits(['discard']);
const preview = ref<HTMLElement>();
const first = ref<HTMLTextAreaElement>();
const editing = ref(false);
const definition = ref('');
const example = ref('');
const pending = ref(false);
const error = ref('');
const revision = ref(0);
watchEffect(cleanup => {
  const session = props.session;
  if (session) cleanup(session.subscribe(() => { revision.value++; }));
});
const current = computed(() => { void revision.value; return props.session?.state; });
const draft = computed(() => {
  if (props.session) return current.value?.draft ?? null;
  const {mdx,example_data} = props.content;
  return artifactObject(mdx) && typeof mdx.source === 'string' && artifactObject(example_data)
    ? {kind:'a2mdx' as const, definition:mdx.source, example:JSON.stringify(example_data,null,2)} : null;
});
const status = computed(() => props.state?.discarded || current.value?.status === 'discarded' ? 'Discarded'
  : props.state?.saved || props.state?.saved_artifact_id || current.value?.status === 'saved' ? 'Created' : 'Draft');
const editable = computed(() => status.value === 'Draft' && current.value?.status !== 'unknown' && !!draft.value &&
  (!!props.reviewRendererDraft || !!props.session?.context.canEdit && !!props.session.context.canSave));
const unchanged = computed(() => props.session ? !current.value?.dirty :
  definition.value === draft.value?.definition && example.value === draft.value?.example);
const busy = computed(() => pending.value || !!props.blocked || !!current.value?.busy);
watchEffect(cleanup => {
  if (!preview.value || !draft.value) return;
  const view = mountArtifactRendererPreview(preview.value, draft.value);
  cleanup(() => view.dispose());
});
watch(() => [props.session,props.reviewRendererDraft], () => {
  if (editing.value && props.session?.state.editor) return;
  pending.value = editing.value = false;
  error.value = '';
});
async function edit() {
  if (!draft.value) return;
  props.session?.beginEditing();
  definition.value = draft.value.definition;
  example.value = draft.value.example;
  error.value = '';
  editing.value = true;
  await nextTick();
  first.value?.setSelectionRange(0,0);
  first.value?.focus();
}
function cancel() {
  props.session?.cancel();
  editing.value = false;
  error.value = '';
}
async function submit(kind:'save'|'create'|'discard') {
  if (!editable.value || busy.value) return;
  error.value = '';
  if (props.session) {
    if (kind === 'discard') emit('discard');
    else if (kind === 'create') await props.session.finalize();
    else {
      await props.session.save();
      editing.value = !!props.session.state.editor;
    }
    return;
  }
  if (!props.reviewRendererDraft || !props.signal) return;
  pending.value = true;
  try {
    const action = kind === 'save' ? {kind,content:artifactDraftContent(props.content,
      {kind:'a2mdx',definition:definition.value,example:example.value})} : {kind};
    await props.reviewRendererDraft(action,props.signal);
  } catch {
    pending.value = false;
    error.value = kind === 'save' ? 'Check the A2MDX source and example JSON, then try saving again.'
      : 'Reopen the draft to check its latest status before trying again.';
  }
}
</script>

<template>
  <AcornStack>
    <DraftHeader :header-status="headerStatus" :header-actions="headerActions" :status="status"
      :name="name" resource="an artifact" :editable="editable" :busy="busy" :editing="editing" :save-disabled="unchanged" :create-disabled="!!current?.draftValidation"
      @edit="edit" @cancel="cancel" @save="submit('save')" @create="submit('create')" @discard="submit('discard')" />
    <AcornInlineAlert v-if="error || current?.validation || current?.message" tone="critical" announcement="assertive">
      <div data-acorn-inline-alert-message>{{ error || current?.validation || current?.message }}</div>
    </AcornInlineAlert>
    <AcornForm v-if="editing" layout="vertical" control-size="md">
      <form @submit.prevent="submit('save')"><AcornStack>
        <AcornTextArea><AcornFormField label="A2MDX source"><textarea dir="ltr" ref="first" v-model="definition" rows="12" :disabled="busy" spellcheck="false" @input="session?.edit({definition:($event.target as HTMLTextAreaElement).value})" /></AcornFormField></AcornTextArea>
        <AcornTextArea><AcornFormField label="Example data"><textarea dir="ltr" v-model="example" rows="10" :disabled="busy" spellcheck="false" @input="session?.edit({example:($event.target as HTMLTextAreaElement).value})" /></AcornFormField></AcornTextArea>
      </AcornStack></form>
    </AcornForm>
    <AcornText v-if="status === 'Discarded'"><p>This draft was discarded.</p></AcornText>
    <div v-else-if="draft" v-show="!editing || !!session" ref="preview" />
    <AcornText v-else><p>The artifact definition is unavailable.</p></AcornText>
    <AcornButton v-if="session && current?.receipt?.resourceId" variant="secondary" size="sm">
      <button type="button" :disabled="busy || current.receipt.assignment === 'unknown'" @click="session.open()">
        {{ current.receipt.assignment === 'assigned' ? 'Return to artifacts' : 'Assign to MainAgent' }}
      </button>
    </AcornButton>
  </AcornStack>
</template>

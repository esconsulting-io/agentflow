<script setup lang="ts">
import AppIcon from '../components/AppIcon.vue';
import type { ChatArtifactRendererContext } from '@es-agentflow/acorn-ui-agentflow';
import { computed, nextTick, ref, watch, watchEffect } from 'vue';
import {
  AcornBox, AcornButton, AcornConfirmationDialog, AcornForm, AcornFormField, AcornInlineAlert,
  AcornInput, AcornTextArea, AcornTooltip, AcornBadge, AcornCodeViewer, AcornDisclosure, AcornHeading, AcornInformationList,
  AcornModelChip, AcornStack, AcornText,
} from '@es-agentflow/acorn-ui-vue';
import { formatModelName } from '../lib/model-display';

const props = defineProps<Pick<ChatArtifactRendererContext, 'headerStatus' | 'headerActions' | 'reviewAgentDraft' | 'signal'> & {
  definition: {
    name: string;
    label?: string | null;
    description?: string;
    llm_config?: { model?: unknown } | null;
    block_mutations?: { body: string }[];
    [key: string]: unknown;
  };
  title: string;
  state?: Readonly<Record<string, unknown>>;
}>();

const name = computed(() => props.definition.label || props.definition.name);
const status = computed(() => props.state?.created ? 'Created' : props.state?.discarded ? 'Discarded' : 'Draft');
const model = computed(() => {
  const value = props.definition.llm_config?.model;
  return typeof value === 'string' ? value : '';
});
const assignments = {
  tool_ids: 'Tools', skill_ids: 'Skills', knowledge_base_ids: 'Knowledge bases',
  guardrail_ids: 'Guardrails', sub_agent_ids: 'Subagents', artifact_type_ids: 'Artifacts',
  prompt_block_ids: 'Prompt blocks', mention_type_ids: 'Mentions',
};
const resources = computed(() => Object.entries(assignments).flatMap(([key, label]) => {
  const ids = props.definition[key];
  return Array.isArray(ids) && ids.length ? [{ label, count: ids.length }] : [];
}));
const mode = ref<'review' | 'edit' | 'discard'>('review');
const busy = ref(false);
const error = ref('');
const form = ref<HTMLFormElement>();
const firstField = ref<HTMLInputElement>();
const discardButton = ref<HTMLButtonElement>();
const editButton = ref<HTMLButtonElement>();
const editable = computed(() => status.value === 'Draft' && !!props.reviewAgentDraft);
watchEffect(cleanup => {
  const header = props.headerActions;
  if (!header || !editable.value) return;
  header.hidden = false;
  cleanup(() => { header.hidden = true; });
});

// The workspace keeps the renderer mounted across saves. Wait for the fresh
// revision before enabling Create so it always uses the reviewed content hash.
const saved = ref(false);
watch(() => props.reviewAgentDraft, () => {
  if (!saved.value) return;
  saved.value = busy.value = false;
  void changeMode('review');
});

async function changeMode(next: typeof mode.value) {
  error.value = '';
  const opener = mode.value === 'discard' ? discardButton : editButton;
  mode.value = next;
  await nextTick();
  if (next === 'edit') firstField.value?.focus();
  if (next === 'review') opener.value?.focus();
}

async function submit(action: Parameters<NonNullable<typeof props.reviewAgentDraft>>[0]) {
  if (!editable.value || !props.reviewAgentDraft || busy.value) return;
  busy.value = true;
  error.value = '';
  mode.value = action.kind === 'save' ? 'edit' : 'review';
  try {
    await props.reviewAgentDraft(action, props.signal);
    saved.value = action.kind === 'save';
  } catch {
    if (!props.signal.aborted) {
      busy.value = false;
      const verb = { create: 'create this agent', save: 'save your edits', discard: 'discard this draft' }[action.kind];
      error.value = `Couldn’t ${verb}. Reopen the draft to check its latest version before trying again.`;
    }
  }
}

function save() {
  const fields = new FormData(form.value!);
  const definition = { ...props.definition, name: String(fields.get('name')).trim(),
    label: String(fields.get('label')).trim() || null, description: String(fields.get('description')).trim() };
  if (definition.block_mutations) definition.block_mutations = definition.block_mutations.map((block, i) =>
    ({ ...block, body: String(fields.get('instructions' + i)) }));
  if (!definition.name || !definition.description) {
    form.value?.querySelector<HTMLInputElement>(definition.name ? 'textarea' : 'input')?.focus();
    error.value = 'Enter a name and description to save the draft.';
    return;
  }
  void submit({ kind: 'save', definition });
}
</script>

<template>
  <AcornStack class="agent-draft">
    <Teleport v-if="headerStatus" :to="headerStatus">
      <AcornBadge size="sm" :tone="status === 'Created' ? 'success' : 'neutral'">{{ status }}</AcornBadge>
    </Teleport>
    <Teleport v-if="editable && headerActions" :to="headerActions">
      <AcornStack direction="inline" class="draft-actions">
        <template v-if="mode === 'edit'">
          <AcornButton variant="ghost" size="sm"><button type="button" :disabled="busy" @click="changeMode('review')">Cancel</button></AcornButton>
          <AcornButton variant="primary" size="sm" :loading="busy"><button type="button" :disabled="busy" @click="form?.requestSubmit()">Save</button></AcornButton>
        </template>
        <template v-else>
          <AcornTooltip><AcornButton variant="ghost" size="icon-sm">
            <button ref="editButton" type="button" aria-label="Edit draft" :disabled="busy" @click="changeMode('edit')"><AppIcon name="action.edit" data-acorn-button-icon="start" /></button>
          </AcornButton><template #content>Edit draft</template></AcornTooltip>
          <AcornTooltip><AcornButton variant="ghost" size="icon-sm">
            <button ref="discardButton" type="button" aria-label="Discard draft" :disabled="busy" @click="changeMode('discard')"><AppIcon name="action.remove" data-acorn-button-icon="start" /></button>
          </AcornButton><template #content>Discard draft</template></AcornTooltip>
          <AcornButton variant="primary" size="sm"><button type="button" :disabled="busy" @click="submit({kind:'create'})">Create</button></AcornButton>
        </template>
      </AcornStack>
    </Teleport>
    <AcornConfirmationDialog v-if="editable" :open="mode === 'discard'" @confirmation-action="$event.detail.action === 'confirm' ? submit({kind:'discard'}) : changeMode('review')">
      <section data-acorn-confirmation-dialog-content>
        <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Discard {{ name }}?</h2></AcornHeading></header>
        <div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>You won’t be able to edit this draft or create an agent from it.</p></AcornText></AcornBox></div>
        <footer>
          <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton>
          <AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Discard draft</button></AcornButton>
        </footer>
      </section>
    </AcornConfirmationDialog>
    <AcornInlineAlert v-if="error" tone="critical" announcement="assertive"><div data-acorn-inline-alert-message><p>{{ error }}</p></div></AcornInlineAlert>
    <AcornForm v-if="editable && mode === 'edit'" layout="vertical" control-size="md">
      <form ref="form" @submit.prevent="save">
        <AcornStack>
          <AcornInput><AcornFormField label="Name"><input ref="firstField" name="name" :value="definition.name" maxlength="255" required :disabled="busy"></AcornFormField></AcornInput>
          <AcornInput><AcornFormField label="Display name"><input name="label" :value="definition.label" maxlength="255" :disabled="busy"></AcornFormField></AcornInput>
          <AcornTextArea><AcornFormField label="Description"><textarea name="description" :value="definition.description" rows="4" required :disabled="busy" /></AcornFormField></AcornTextArea>
          <AcornTextArea v-for="(block,i) in definition.block_mutations" :key="i"><AcornFormField label="Instructions"><textarea :name="'instructions'+i" :value="block.body" rows="6" required :disabled="busy" /></AcornFormField></AcornTextArea>
        </AcornStack>
      </form>
    </AcornForm>
    <template v-else>
      <AcornHeading v-if="name !== title" size="lg"><h3>{{ name }}</h3></AcornHeading>
      <AcornText v-if="definition.description" tone="secondary"><p>{{ definition.description }}</p></AcornText>
      <AcornStack v-if="definition.block_mutations?.length" class="section">
        <AcornHeading size="md"><h3>Instructions</h3></AcornHeading>
        <AcornText v-for="(block, i) in definition.block_mutations" :key="i"><p class="instructions">{{ block.body }}</p></AcornText>
      </AcornStack>
      <AcornInformationList v-if="model" layout="list" value-width="full">
        <dl><div><dt>Model</dt><dd><AcornModelChip :model="model" :label="formatModelName(model)" presentation="inline" /></dd></div></dl>
      </AcornInformationList>
      <AcornStack v-if="resources.length" class="section">
        <AcornHeading size="md"><h3>Selected resources</h3></AcornHeading>
        <AcornInformationList layout="list" value-width="full">
          <dl>
            <div v-for="item in resources" :key="item.label"><dt>{{ item.label }}</dt><dd>{{ item.count }}</dd></div>
          </dl>
        </AcornInformationList>
      </AcornStack>
      <AcornDisclosure label="Full definition" content-gap="--acorn-space-sm" content-alignment="edge" size="sm">
        <AcornCodeViewer :content="JSON.stringify(definition, null, 2)" language="json" label="Agent definition" wrap :line-numbers="false" />
      </AcornDisclosure>
    </template>
  </AcornStack>
</template>

<style scoped>
.draft-actions { align-items: center; --acorn-stack-gap: var(--acorn-space-xs); }
.agent-draft { overflow-wrap: anywhere; }
.section { --acorn-stack-gap: var(--acorn-space-sm); }
.instructions { white-space: pre-wrap; }
</style>

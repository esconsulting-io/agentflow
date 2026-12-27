<script setup lang="ts">
import type { GuardrailDefinition, KnowledgeBaseDefinition } from './renderers';
import DraftHeader from './DraftHeader.vue';
import type { ChatArtifactRendererContext, ChatRepository } from '@es-agentflow/acorn-ui-agentflow';
import { computed, nextTick, ref, watch } from 'vue';
import {
  AcornBadge, AcornButton, AcornLoadingIndicator, AcornForm, AcornSelect, AcornFormField, AcornInlineAlert,
  AcornInput, AcornTextArea, AcornCodeViewer, AcornDisclosure, AcornHeading, AcornInformationList,
  AcornModelChip, AcornStack, AcornText,
} from '@es-agentflow/acorn-ui-vue';
import { formatModelName } from '../lib/model-display';

const props = defineProps<Pick<ChatArtifactRendererContext, 'headerStatus' | 'headerActions' | 'signal'> & {
  review?: ChatArtifactRendererContext['reviewResourceDraft'];
  knowledgeBase?: KnowledgeBaseDefinition;
  files?: ChatRepository['files'];
  guardrail?: GuardrailDefinition;
  agent?: {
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

const definition = computed(() => props.knowledgeBase ?? props.guardrail ?? props.agent!);
const kind = computed(() => props.knowledgeBase ? 'knowledge base' : props.guardrail ? 'guardrail' : 'agent');
const source = computed(() => props.knowledgeBase?.source);
const sourceFiles = ref<(string | null)[]>([]);
const incompleteSource = computed(() => source.value?.type === 'files'
  ? !sourceFiles.value.length || sourceFiles.value.includes(null)
  : source.value?.type === 'website' && !validWebsite(source.value.url));
const validWebsite = (url: string) => {
  if (!URL.canParse(url)) return false;
  const parsed = new URL(url);
  return ['http:', 'https:'].includes(parsed.protocol) && !parsed.username && !parsed.password;
};
watch(() => source.value?.type === 'files' ? source.value.file_ids : undefined, async (ids, _, cleanup) => {
  sourceFiles.value = [];
  if (!ids) return;
  const controller = new AbortController();
  cleanup(() => controller.abort());
  const names = await Promise.all(ids.map(async id => {
    try {
      const file = await props.files?.status(id, undefined, controller.signal);
      return file?.name ?? null;
    } catch { return null; }
  }));
  if (!controller.signal.aborted) sourceFiles.value = names;
}, { immediate: true });
const name = computed(() => props.agent?.label || definition.value.name);
const execution = ref('');
const violation = ref('');
const checks = computed(() => {
  const rule = props.guardrail;
  if (!rule) return '';
  const item = rule.stage === 'prompt' ? 'user message' : 'agent response';
  if (rule.cadence === 'first_message') return 'First ' + item;
  return rule.check_every_n_messages === 1 ? 'Every ' + item : 'Every ' + rule.check_every_n_messages + ' ' + item + 's';
});
const status = computed(() => props.state?.created ? 'Created' : props.state?.discarded ? 'Discarded' : 'Draft');
const model = computed(() => {
  const value = props.guardrail?.model ?? props.agent?.llm_config?.model;
  return typeof value === 'string' ? value : '';
});
const assignments = {
  tool_ids: 'Tools', skill_ids: 'Skills', knowledge_base_ids: 'Knowledge bases',
  guardrail_ids: 'Guardrails', sub_agent_ids: 'Subagents', artifact_type_ids: 'Artifacts',
  prompt_block_ids: 'Prompt blocks', mention_type_ids: 'Mentions',
};
const resources = computed(() => Object.entries(assignments).flatMap(([key, label]) => {
  const ids = props.agent?.[key];
  return Array.isArray(ids) && ids.length ? [{ label, count: ids.length }] : [];
}));
const mode = ref<'review' | 'edit'>('review');
const busy = ref(false);
const error = ref('');
const form = ref<HTMLFormElement>();
const firstField = ref<HTMLInputElement>();
const editable = computed(() => status.value === 'Draft' && !!props.review);
// The workspace keeps the renderer mounted across saves. Wait for the fresh
// revision before enabling Create so it always uses the reviewed content hash.
const saved = ref(false);
watch(() => props.review, () => {
  if (!saved.value) return;
  saved.value = busy.value = false;
  void changeMode('review');
});

async function changeMode(next: typeof mode.value) {
  error.value = '';
  if (next === 'edit' && props.guardrail) {
    execution.value = props.guardrail.execution_mode;
    violation.value = props.guardrail.on_violation;
  }
  mode.value = next;
  await nextTick();
  if (next === 'edit') firstField.value?.focus();
}

async function submit(action: Parameters<NonNullable<typeof props.review>>[0]) {
  if (!editable.value || !props.review || busy.value) return;
  busy.value = true;
  error.value = '';
  mode.value = action.kind === 'save' ? 'edit' : 'review';
  try {
    await props.review(action, props.signal);
    saved.value = action.kind === 'save';
  } catch {
    if (!props.signal.aborted) {
      busy.value = false;
      const verb = { create: 'create this ' + kind.value, save: 'save your edits', discard: 'discard this draft' }[action.kind];
      error.value = `Couldn’t ${verb}. Reopen the draft to check its latest version before trying again.`;
    }
  }
}

function save() {
  const fields = new FormData(form.value!);
  const text = (key: string) => String(fields.get(key)).trim();
  const common = { name: text('name'), description: text('description') };
  if (props.knowledgeBase) {
    const original = props.knowledgeBase;
    const tags = text('tags') === original.tags.join(', ') ? original.tags : text('tags').split(',').map(tag => tag.trim()).filter(Boolean);
    if (!common.name || !common.description || tags.length > 20) {
      error.value = 'Enter a name, description and no more than 20 tags.';
      return;
    }
    const next = original.source.type === 'files' ? original.source : {
      type: 'website', url: text('url'), max_crawl_pages: Number(text('pages')), max_crawl_depth: Number(text('depth')),
    };
    if ('url' in next && !validWebsite(next.url)) {
      error.value = 'Enter an HTTP or HTTPS address without credentials.';
      return;
    }
    void submit({ kind: 'save', definition: { ...original, ...common, tags, source: next } });
    return;
  }
  if (props.guardrail) {
    const policy = text('policy');
    const replacement = text('replacement_message');
    if (!common.name || !policy || !replacement) {
      error.value = 'Enter a name, policy and replacement message.';
      return;
    }
    void submit({ kind: 'save', definition: { ...props.guardrail, ...common, policy, replacement_message: replacement,
      execution_mode: execution.value, on_violation: violation.value } });
    return;
  }
  const definition = { ...props.agent, ...common, label: text('label') || null };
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
  <AcornStack class="resource-draft">
    <DraftHeader :header-status="headerStatus" :header-actions="headerActions" :name="name" :resource="knowledgeBase ? 'a knowledge base' : guardrail ? 'a guardrail' : 'an agent'"
      :create-disabled="incompleteSource"
      :status="status" :editable="editable" :busy="busy" :editing="mode === 'edit'"
      @edit="changeMode('edit')" @cancel="changeMode('review')" @save="form?.requestSubmit()"
      @create="submit({kind:'create'})" @discard="submit({kind:'discard'})" />
    <AcornInlineAlert v-if="error" tone="critical" announcement="assertive"><div data-acorn-inline-alert-message><p>{{ error }}</p></div></AcornInlineAlert>
    <AcornForm v-if="editable && mode === 'edit'" layout="vertical" control-size="md">
      <form ref="form" @submit.prevent="save">
        <AcornStack>
          <AcornInput><AcornFormField label="Name"><input ref="firstField" name="name" :defaultValue="definition.name" maxlength="255" required :readonly="busy"></AcornFormField></AcornInput>
          <AcornInput v-if="agent"><AcornFormField label="Display name"><input name="label" :defaultValue="agent.label" maxlength="255" :readonly="busy"></AcornFormField></AcornInput>
          <AcornTextArea><AcornFormField label="Description"><textarea name="description" :defaultValue="definition.description" rows="4" :required="!guardrail" :maxlength="guardrail ? 1024 : undefined" :readonly="busy" /></AcornFormField></AcornTextArea>
          <template v-if="knowledgeBase">
            <template v-if="source?.type === 'website'">
              <AcornInput><AcornFormField label="Website URL"><input name="url" type="text" inputmode="url" autocomplete="url" required :defaultValue="source.url" :readonly="busy"></AcornFormField></AcornInput>
              <AcornStack direction="inline" class="limits">
                <AcornInput><AcornFormField label="Page limit"><input name="pages" type="number" required min="1" max="100" :defaultValue="source.max_crawl_pages" :readonly="busy"></AcornFormField></AcornInput>
                <AcornInput><AcornFormField label="Crawl depth"><input name="depth" type="number" required min="0" max="10" :defaultValue="source.max_crawl_depth" :readonly="busy"></AcornFormField></AcornInput>
              </AcornStack>
            </template>
            <AcornInput><AcornFormField label="Tags" help-text="Separate tags with commas."><input name="tags" :defaultValue="knowledgeBase.tags.join(', ')" :readonly="busy"></AcornFormField></AcornInput>
          </template>
          <template v-if="guardrail">
            <AcornFormField label="Execution mode">
              <AcornSelect :value="execution" @select-change-request="execution = $event.detail.value ?? execution">
                <select data-acorn-select-control :disabled="busy"><option value="blocking">Blocking</option><option value="background">Background</option></select>
              </AcornSelect>
            </AcornFormField>
            <AcornFormField v-if="guardrail.stage === 'response'" label="On violation">
              <AcornSelect :value="violation" @select-change-request="violation = $event.detail.value ?? violation">
                <select data-acorn-select-control :disabled="busy"><option value="correct">Correct the response</option><option value="replace">Replace the response</option></select>
              </AcornSelect>
            </AcornFormField>
            <AcornTextArea><AcornFormField label="Policy"><textarea name="policy" :defaultValue="guardrail.policy" rows="9" maxlength="8000" required :readonly="busy" /></AcornFormField></AcornTextArea>
            <AcornTextArea><AcornFormField label="Replacement message"><textarea name="replacement_message" :defaultValue="guardrail.replacement_message" rows="3" maxlength="2000" required :readonly="busy" /></AcornFormField></AcornTextArea>
          </template>
          <AcornTextArea v-for="(block,i) in agent?.block_mutations" :key="i"><AcornFormField label="Instructions"><textarea :name="'instructions'+i" :defaultValue="block.body" rows="6" required :readonly="busy" /></AcornFormField></AcornTextArea>
        </AcornStack>
      </form>
    </AcornForm>
    <template v-else>
      <AcornHeading v-if="name !== title" size="lg"><h3>{{ name }}</h3></AcornHeading>
      <AcornText v-if="definition.description" tone="secondary"><p>{{ definition.description }}</p></AcornText>
      <template v-if="knowledgeBase">
        <AcornStack v-if="source?.type === 'website'" gap="--acorn-space-sm">
          <AcornHeading size="md"><h3>Website</h3></AcornHeading>
          <AcornButton v-if="validWebsite(source.url)" variant="link" size="sm">
            <a :href="source.url" target="_blank" rel="noopener noreferrer">{{ source.url.replace(/^https:\/\//i, '') }}</a>
          </AcornButton>
          <AcornText v-else><p>Edit the draft to add a valid HTTP or HTTPS address without credentials.</p></AcornText>
        </AcornStack>
        <AcornStack v-else gap="--acorn-space-sm">
          <AcornHeading size="md"><h3>Source files</h3></AcornHeading>
          <AcornLoadingIndicator v-if="!sourceFiles.length" aria-label="Loading source files" />
          <AcornText v-for="(file, index) in sourceFiles" :key="index"><p>{{ file ?? 'File unavailable. Reopen the draft to retry.' }}</p></AcornText>
        </AcornStack>
        <AcornInformationList v-if="source?.type === 'website' || knowledgeBase.tags.length" layout="list" value-width="full">
          <dl>
            <template v-if="source?.type === 'website'">
              <div><dt>Page limit</dt><dd>{{ source.max_crawl_pages }}</dd></div>
              <div><dt>Crawl depth</dt><dd>{{ source.max_crawl_depth }}</dd></div>
            </template>
            <div v-if="knowledgeBase.tags.length"><dt>Tags</dt><dd><AcornStack direction="inline" gap="--acorn-space-xs">
              <AcornBadge v-for="(tag, i) in knowledgeBase.tags" :key="i" size="sm" overflow="wrap">{{ tag }}</AcornBadge>
            </AcornStack></dd></div>
          </dl>
        </AcornInformationList>
      </template>
      <AcornStack v-if="agent?.block_mutations?.length" class="section">
        <AcornHeading size="md"><h3>Instructions</h3></AcornHeading>
        <AcornText v-for="(block, i) in agent?.block_mutations" :key="i"><p class="instructions">{{ block.body }}</p></AcornText>
      </AcornStack>
      <AcornInformationList v-if="model" layout="list" value-width="full">
        <dl>
          <template v-if="guardrail">
            <div><dt>Checks</dt><dd>{{ checks }}</dd></div>
            <div><dt>Execution</dt><dd>{{ guardrail.execution_mode === 'blocking' ? 'Blocking' : 'Background' }}</dd></div>
            <div v-if="guardrail.stage === 'response'"><dt>On violation</dt><dd>{{ guardrail.on_violation === 'correct' ? 'Correct the response' : 'Replace the response' }}</dd></div>
          </template>
          <div><dt>Model</dt><dd><AcornModelChip :model="model" :label="formatModelName(model)" presentation="inline" /></dd></div></dl>
      </AcornInformationList>
      <AcornStack v-if="resources.length" class="section">
        <AcornHeading size="md"><h3>Selected resources</h3></AcornHeading>
        <AcornInformationList layout="list" value-width="full">
          <dl>
            <div v-for="item in resources" :key="item.label"><dt>{{ item.label }}</dt><dd>{{ item.count }}</dd></div>
          </dl>
        </AcornInformationList>
      </AcornStack>
      <template v-if="guardrail">
        <AcornStack v-if="guardrail.stage === 'prompt' || guardrail.execution_mode === 'blocking'" class="section">
          <AcornHeading size="md"><h3>Replacement message</h3></AcornHeading>
          <AcornText><p class="instructions">{{ guardrail.replacement_message }}</p></AcornText>
        </AcornStack>
        <AcornDisclosure open label="Policy" content-gap="--acorn-space-sm" content-alignment="edge" size="sm">
          <AcornText><p class="instructions">{{ guardrail.policy }}</p></AcornText>
        </AcornDisclosure>
      </template>
      <AcornDisclosure v-else-if="agent" label="Full definition"  content-gap="--acorn-space-sm" content-alignment="edge" size="sm">
        <AcornCodeViewer :content="JSON.stringify(definition, null, 2)" language="json" label="Agent definition" wrap :line-numbers="false" />
      </AcornDisclosure>
    </template>
  </AcornStack>
</template>

<style scoped>
.limits > * { flex: 1 1 8rem; }
.resource-draft { overflow-wrap: anywhere; }
.section { --acorn-stack-gap: var(--acorn-space-sm); }
.instructions { white-space: pre-wrap; }
</style>

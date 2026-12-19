<script setup lang="ts">
import { nextTick, ref } from 'vue';
import {
  AcornBadge, AcornButton, AcornForm, AcornFormField, AcornInput, AcornList, AcornText,
} from '@esconsulting-io/acorn-ui-vue';
import AppIcon from '../AppIcon.vue';

const props = defineProps<{ tags: readonly string[]; editing: boolean; disabled: boolean }>();
const emit = defineEmits<{ change: [tags: string[]] }>();
const input = defineModel<string>('input', { required: true });
const field = ref<HTMLInputElement | null>(null);
const error = ref('');

function add() {
  const tag = input.value.trim();
  if (props.disabled || !tag) return;
  if (props.tags.includes(tag)) error.value = 'This tag already exists. Enter a different tag.';
  else {
    emit('change', [...props.tags, tag]);
    reset();
  }
  field.value?.focus();
}

async function remove(index: number) {
  if (props.disabled) return;
  emit('change', props.tags.filter((_tag, position) => position !== index));
  await nextTick();
  field.value?.focus();
}

function reset() {
  input.value = '';
  error.value = '';
}

defineExpose({ reset });
</script>

<template>
  <div class="skill-tags">
    <AcornList v-if="tags.length" direction="inline">
      <ul class="skill-tag-list" role="list" aria-label="Skill tags">
        <li v-for="(tag, index) in tags" :key="index + ':' + tag">
          <AcornBadge size="sm">
            <span v-if="editing" data-acorn-badge-primary><span data-acorn-badge-label>{{ tag }}</span></span>
            <span v-else>{{ tag }}</span>
            <button v-if="editing" type="button" data-acorn-badge-action :aria-label="`Remove tag ${tag}`" :disabled="disabled" @click="remove(index)">
              <AppIcon name="action.close" />
            </button>
          </AcornBadge>
        </li>
      </ul>
    </AcornList>
    <AcornText v-else-if="!editing" size="md"><span>None</span></AcornText>
    <AcornForm v-if="editing" layout="vertical" control-size="sm">
      <form class="skill-tag-entry" aria-label="Add a tag" @submit.prevent="add">
        <AcornInput>
          <AcornFormField label="Tag name" label-visibility="visually-hidden" :error-message="error">
            <input ref="field" v-model="input" type="text" placeholder="Add a tag" :disabled="disabled"
              :aria-invalid="error ? 'true' : undefined" @input="error = ''" />
          </AcornFormField>
        </AcornInput>
        <AcornButton class="skill-add-tag" variant="secondary" size="sm" icon-only>
          <button type="submit" aria-label="Add tag" :disabled="disabled || !input.trim()">
            <AppIcon name="action.add" data-acorn-button-icon="start" />
          </button>
        </AcornButton>
      </form>
    </AcornForm>
  </div>
</template>

<style scoped>
.skill-tags, .skill-tag-entry {
  display: grid;
  gap: var(--acorn-space-xs);
}

.skill-tag-list { gap: var(--acorn-space-xs); }

.skill-tag-entry {
  --acorn-form-field-row-gap: var(--acorn-space-xs);

  grid-template-columns: minmax(0, 1fr) auto;
  align-items: start;
}

.skill-add-tag { margin-block-start: var(--acorn-form-field-row-gap); }
</style>

<script setup lang="ts">
import { nextTick, ref } from 'vue';
import { AcornButton, AcornFormField, AcornInput, AcornStack, AcornTooltip } from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import { createMentionChoice, mentionChoiceErrors, moveMentionChoice, type MentionChoice } from '../../lib/mentions-draft';
const props = defineProps<{ choices: readonly MentionChoice[]; trigger: string }>();
const emit = defineEmits<{ change: [choices: MentionChoice[]] }>();
const root = ref<HTMLElement | null>(null);
function update(id: string, field: 'name' | 'subtitle', value: string) { emit('change', props.choices.map(choice => choice.id === id ? { ...choice, [field]: value } : choice)); }
async function move(id: string, offset: -1 | 1) {
  const active = document.activeElement;
  emit('change', moveMentionChoice(props.choices, id, offset)); await nextTick();
  if (active instanceof HTMLButtonElement && active.isConnected) active.focus({ preventScroll: true });
}
async function remove(id: string) {
  if (props.choices.length < 2) return;
  const index = props.choices.findIndex(choice => choice.id === id), active = document.activeElement;
  const recover = active instanceof HTMLElement && root.value?.contains(active);
  const next = props.choices.filter(choice => choice.id !== id), target = next[Math.min(index, next.length - 1)]!;
  emit('change', next); await nextTick();
  if (recover && document.activeElement === document.body) root.value?.querySelector<HTMLInputElement>(`[data-choice-id="${CSS.escape(target.id)}"] input`)?.focus({ preventScroll: true });
}
</script>
<template>
  <section ref="root" aria-label="Choices"><AcornStack>
    <div class="mention-choice-heading"><AcornHeading size="sm"><h3>Choices</h3></AcornHeading><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('change', [...choices, createMentionChoice()])"><AppIcon name="action.add" data-acorn-button-icon="start" />Add choice</button></AcornButton></div>
    <AcornText size="sm" tone="secondary"><p>Set the order people see after typing {{ trigger }}.</p></AcornText>
    <section v-for="(choice, index) in choices" :key="choice.id" :data-choice-id="choice.id" :aria-label="`Choice ${index + 1}`"><AcornStack>
      <AcornInput><AcornFormField :label="`Choice ${index + 1} name`" :error-message="mentionChoiceErrors(choice).name || ''"><input type="text" :name="`choice-${choice.id}-name`" :value="choice.name" :aria-invalid="Boolean(mentionChoiceErrors(choice).name)" @input="update(choice.id, 'name', ($event.target as HTMLInputElement).value)" /></AcornFormField></AcornInput>
      <AcornInput><AcornFormField :label="`Choice ${index + 1} secondary text`" :error-message="mentionChoiceErrors(choice).subtitle || ''"><input type="text" :name="`choice-${choice.id}-subtitle`" :value="choice.subtitle" :aria-invalid="Boolean(mentionChoiceErrors(choice).subtitle)" @input="update(choice.id, 'subtitle', ($event.target as HTMLInputElement).value)" /></AcornFormField></AcornInput>
      <div class="mention-choice-actions">
        <AcornTooltip><AcornButton variant="ghost" size="sm"><button type="button" :aria-label="`Move choice ${index + 1} up`" :aria-disabled="index === 0 ? 'true' : undefined" @click="index > 0 && move(choice.id, -1)"><AppIcon name="action.sort-asc" data-acorn-button-icon="start" /></button></AcornButton><template #content><span>{{ index === 0 ? 'Already the first choice.' : 'Move up' }}</span></template></AcornTooltip>
        <AcornTooltip><AcornButton variant="ghost" size="sm"><button type="button" :aria-label="`Move choice ${index + 1} down`" :aria-disabled="index === choices.length - 1 ? 'true' : undefined" @click="index < choices.length - 1 && move(choice.id, 1)"><AppIcon name="action.sort-desc" data-acorn-button-icon="start" /></button></AcornButton><template #content><span>{{ index === choices.length - 1 ? 'Already the last choice.' : 'Move down' }}</span></template></AcornTooltip>
        <AcornTooltip><AcornButton variant="ghost" size="sm"><button type="button" :aria-label="`Remove choice ${index + 1}`" :aria-disabled="choices.length === 1 ? 'true' : undefined" @click="remove(choice.id)"><AppIcon name="action.remove" data-acorn-button-icon="start" /></button></AcornButton><template #content><span>{{ choices.length === 1 ? 'Keep at least one choice.' : 'Remove choice' }}</span></template></AcornTooltip>
      </div>
    </AcornStack></section>
  </AcornStack></section>
</template>
<style scoped>
.mention-choice-heading { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: var(--acorn-space-sm); }
.mention-choice-actions { display: flex; flex-wrap: wrap; gap: var(--acorn-space-xs); }
</style>

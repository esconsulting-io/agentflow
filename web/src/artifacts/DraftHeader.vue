<script setup lang="ts">
import { computed, nextTick, ref, watch, watchEffect } from 'vue';
import { AcornBadge, AcornBox, AcornButton, AcornConfirmationDialog, AcornHeading, AcornText, AcornTooltip } from '@es-agentflow/acorn-ui-vue';
import TableRowActions, { type TableRowAction } from '../components/tables/TableRowActions.vue';
import AppIcon from '../components/AppIcon.vue';

const props = defineProps<{
  headerStatus?: HTMLElement; headerActions?: HTMLElement; resource: 'a knowledge base' | 'a guardrail' | 'an agent' | 'an artifact' | 'an email';
  status: string; name: string; editable: boolean; busy: boolean; editing: boolean; saveDisabled?: boolean; createDisabled?: boolean;
}>();
const emit = defineEmits(['save','create','discard','edit','cancel']);
const confirming = ref(false);
const requested = ref<'create' | 'discard' | 'save'>();
watch(() => props.busy, busy => { if (!busy) requested.value = undefined; });
async function request(action: 'create' | 'discard' | 'save') {
  if (props.busy || requested.value) return;
  requested.value = action;
  emit(action);
  // Validation can stop a request before the parent starts a write.
  await nextTick();
  if (!props.busy) requested.value = undefined;
}
const discardButton = ref<HTMLButtonElement>();
const editButton = ref<HTMLButtonElement | InstanceType<typeof TableRowActions>>();
const menu = computed<TableRowAction[]>(() => [
  {id:'source',label:'Edit source',icon:'action.edit',disabled:props.busy},
  {id:'discard',label:'Discard draft',icon:'action.remove',destructive:true,disabled:props.busy},
]);
watchEffect(cleanup => {
  const header = props.headerActions;
  if (!header || !props.editable) return;
  header.hidden = false;
  cleanup(() => { header.hidden = true; });
});

watch(() => props.editing, async editing => {
  if (!editing) { await nextTick(); editButton.value?.focus(); }
});
function changeMode(next: 'edit' | 'review' | 'discard') {
  if (next === 'discard') confirming.value = true;
  else if (confirming.value) {
    confirming.value = false;
    void nextTick(() => (discardButton.value ?? editButton.value)?.focus());
  } else if (next === 'edit') emit('edit');
  else emit('cancel');
}
function confirmDiscard() {
  confirming.value = false;
  void request('discard');
}
</script>
<template>
    <Teleport v-if="headerStatus" :to="headerStatus">
      <AcornBadge size="sm" :tone="status === 'Created' || status === 'Sent' ? 'success' : 'neutral'">{{ status }}</AcornBadge>
    </Teleport>
    <Teleport v-if="editable && headerActions" :to="headerActions">
      <div class="draft-actions">
        <slot v-if="resource === 'an email'" />
        <template v-else-if="editing">
          <AcornButton variant="ghost" size="sm"><button type="button" :disabled="busy" @click="changeMode('review')">Cancel</button></AcornButton>
          <AcornButton variant="primary" size="sm" :loading="busy && requested === 'save'"><button type="button" :disabled="(busy && requested !== 'save') || saveDisabled" @click="request('save')">Save</button></AcornButton>
        </template>
        <template v-else>
          <TableRowActions :loading="busy && requested === 'discard'" v-if="resource === 'an artifact'" ref="editButton" :name="name" :actions="menu" @select="changeMode($event === 'discard' ? 'discard' : 'edit')" />
          <AcornTooltip v-else><AcornButton variant="ghost" size="icon-sm">
            <button ref="editButton" type="button" aria-label="Edit draft" :disabled="busy" @click="changeMode('edit')"><AppIcon name="action.edit" data-acorn-button-icon="start" /></button>
          </AcornButton><template #content>Edit draft</template></AcornTooltip>
          <AcornTooltip v-if="resource !== 'an artifact'"><AcornButton variant="ghost" size="icon-sm" :loading="busy && requested === 'discard'">
            <button ref="discardButton" type="button" aria-label="Discard draft" :disabled="busy && requested !== 'discard'" @click="changeMode('discard')"><AppIcon name="action.remove" data-acorn-button-icon="start" /></button>
          </AcornButton><template #content>Discard draft</template></AcornTooltip>
          <AcornButton variant="primary" size="sm" :loading="busy && requested === 'create'"><button type="button" :disabled="(busy && requested !== 'create') || createDisabled" @click="request('create')">Create</button></AcornButton>
        </template>
      </div>
    </Teleport>
    <AcornConfirmationDialog v-if="editable && resource !== 'an email'" :open="confirming" @confirmation-action="$event.detail.action === 'confirm' ? confirmDiscard() : changeMode('review')">
      <section data-acorn-confirmation-dialog-content>
        <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Discard {{ name }}?</h2></AcornHeading></header>
        <div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>You won’t be able to edit this draft or create {{ resource }} from it.</p></AcornText></AcornBox></div>
        <footer>
          <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton>
          <AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Discard draft</button></AcornButton>
        </footer>
      </section>
    </AcornConfirmationDialog>
</template>
<style scoped>
.draft-actions { display: flex; align-items: center; }
@media (min-width: 21rem) { .draft-actions { gap: var(--acorn-space-xs); } }
</style>

<script setup lang="ts">
import { computed } from 'vue';
import { AcornButton, AcornInlineAlert, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import { AcornText } from '../AcornTypography';
import type { SkillsCompanionView } from '../../lib/skills';

const props = defineProps<{ view: SkillsCompanionView; editing?: boolean }>();
const editor = computed(() => props.view.editor);
</script>

<template>
  <AcornStack gap="--acorn-space-sm">
    <AcornInlineAlert v-if="editor?.error || view.edit?.error" :tone="editor?.recovery ? 'warning' : 'critical'" announcement="assertive">
      <div data-acorn-inline-alert-message>{{ editor?.error || view.edit?.error }}</div>
    </AcornInlineAlert>
    <AcornText v-if="editor?.status" role="status" size="sm"><p>{{ editor.status }}</p></AcornText>
    <AcornText v-if="!editing && view.readOnlyReason" size="sm"><p>{{ view.readOnlyReason }}</p></AcornText>
    <div v-if="editor?.recovery" class="skill-recovery-actions">
      <AcornButton v-if="editor.recovery.check" variant="secondary" size="sm">
        <button type="button" :disabled="editor.recovery.pending" @click="editor.recovery.check()">{{ editor.recovery.checkLabel || 'Check saved state' }}</button>
      </AcornButton>
      <AcornButton v-if="editor.recovery.reload" variant="secondary" size="sm">
        <button type="button" :disabled="editor.recovery.pending" @click="editor.recovery.reload()">Reload current values</button>
      </AcornButton>
    </div>
  </AcornStack>
</template>

<style scoped>
.skill-recovery-actions { display: flex; flex-wrap: wrap; gap: var(--acorn-space-sm); }
</style>

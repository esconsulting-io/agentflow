<script setup lang="ts">
import { computed } from 'vue';
import { AcornBadge, AcornBox, AcornButton, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import { AcornText } from '../AcornTypography';
import type { KnowledgeBaseCreationStore } from '../../lib/knowledge-base-creation';
const props=defineProps<{store:KnowledgeBaseCreationStore}>();
const entries=computed(()=>props.store.entries.value.filter(entry=>entry.phase!=='rejected'));
const phaseLabels = {
  preparing: 'Preparing…',
  submitting: 'Submitting…',
  accepted: 'Accepted',
  rejected: 'Rejected',
  uncertain: 'Outcome unknown',
};
</script>
<template>
  <AcornBox v-if="entries.length"><section aria-label="Knowledge base creation activity"><AcornStack>
    <article v-for="entry in entries" :key="entry.submissionId" class="kb-creation-activity">
      <AcornText size="sm"><p><strong>{{ entry.name }}</strong> · {{ entry.targetLabel }}</p></AcornText>
      <AcornBadge size="sm" :tone="!entry.removed && entry.indexingOutcome==='Ready' ? 'success' : entry.phase==='uncertain'||entry.indexingOutcome==='Failed'||entry.operation?.status==='failed' ? 'warning' : 'neutral'">
        {{ (entry.removed ? null : entry.indexingOutcome) ?? phaseLabels[entry.phase] }}
      </AcornBadge>
      <AcornText v-if="entry.operation && entry.indexingOutcome!=='Ready'" size="sm"><p>{{ entry.operation.id }} · {{ entry.operation.status }}<template v-if="entry.operation.progress_percent!==null"> · {{ entry.operation.progress_percent }}%</template></p></AcornText>
      <AcornText v-if="entry.operation?.safe_error" size="sm"><p>{{ entry.operation.safe_error.message }}<template v-if="entry.operation.safe_error.diagnostic_ref"> · {{ entry.operation.safe_error.diagnostic_ref }}</template></p></AcornText>
      <AcornText v-if="entry.phase==='accepted'" size="sm">
        <p v-if="entry.removed">Deletion accepted for knowledge base {{ entry.id }}.</p>
        <p v-else-if="entry.id">Knowledge base ID: {{ entry.id }}.<template v-if="!entry.indexingOutcome"> Indexing may still be in progress.</template></p>
        <p v-else>No knowledge base ID has been returned yet.</p>
      </AcornText>
      <AcornText v-if="entry.error" size="sm"><p>{{ entry.error }}</p></AcornText>
      <AcornButton v-if="(entry.operation && entry.indexingOutcome!=='Ready') || entry.phase==='uncertain'" variant="secondary" size="sm"><button type="button" :disabled="entry.checking||entry.phase==='submitting'" @click="store.check(entry.submissionId)">{{ entry.checking?'Checking…':'Check creation status' }}</button></AcornButton>
    </article>
  </AcornStack></section></AcornBox>
</template>
<style scoped>.kb-creation-activity{display:flex;align-items:center;flex-wrap:wrap;gap:var(--acorn-space-sm)}.kb-creation-activity p{overflow-wrap:anywhere}</style>

<script setup lang="ts">
import { AcornBadge,AcornBox,AcornButton,AcornLoadingIndicator,AcornStack } from '@es-agentflow/acorn-ui-vue';
import { AcornText } from '../AcornTypography';
import type { KnowledgeBaseRowOperations } from '../../lib/knowledge-base-row-operations';
defineProps<{store:KnowledgeBaseRowOperations}>();
</script>
<template>
 <AcornBox v-if="store.entries.value.length"><section aria-label="Knowledge base row operations"><AcornStack>
  <article v-for="entry in store.entries.value" :key="entry.key" class="kb-row-operation">
   <AcornText size="sm"><p><strong>{{ entry.name }}</strong> · {{ entry.targetLabel }}</p></AcornText>
   <template v-if="entry.phase==='pending'"><AcornLoadingIndicator variant="spinner" /><AcornText size="sm"><p>{{ entry.kind==='refresh'?'Refreshing…':'Deleting…' }}</p></AcornText></template>
   <AcornBadge v-else size="sm" :tone="entry.error||entry.readbackError||entry.job?.status==='failed'?'warning':'neutral'">{{ entry.phase==='accepted'?(entry.kind==='refresh'?'Refresh accepted':'Delete accepted'):entry.phase==='uncertain'?'Outcome unknown':(entry.kind==='refresh'?'Refresh rejected':'Delete rejected') }}</AcornBadge>
   <AcornText v-if="entry.job" size="sm"><p>{{ entry.job.job_id }} · {{ entry.job.status }} · {{ entry.job.progress.percent }}%<template v-if="entry.job.error"> · {{ entry.job.error.message }}</template></p></AcornText>
   <AcornText v-if="entry.kind==='refresh'&&entry.job&&['queued','processing'].includes(entry.job.status)" size="sm"><p>Index completion has not been confirmed.</p></AcornText>
   <AcornText v-if="entry.error||entry.readbackError" size="sm" role="alert"><p>{{ entry.error }} {{ entry.readbackError }}</p></AcornText>
   <AcornButton v-if="entry.phase==='accepted'||entry.phase==='uncertain'" variant="secondary" size="sm"><button type="button" :disabled="entry.checking" @click="store.reconcile(entry.key)">{{ entry.kind==='refresh'?'Check refresh status':'Reconcile deletion' }}</button></AcornButton>
  </article>
 </AcornStack></section></AcornBox>
</template>
<style scoped>.kb-row-operation{display:flex;align-items:center;flex-wrap:wrap;gap:var(--acorn-space-sm)}.kb-row-operation p{overflow-wrap:anywhere}</style>

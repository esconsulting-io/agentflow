<script setup lang="ts">
import {computed} from 'vue';
import {AcornBadge,AcornBox,AcornButton,AcornLoadingIndicator,AcornStack} from '@es-agentflow/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import type {KnowledgeBaseFileOperations} from '../../lib/knowledge-base-files';
const props=defineProps<{store:KnowledgeBaseFileOperations;record?:{contextKey:string;id:string}}>();
const entries=computed(()=>{
 const record=props.record;
 return record
  ? props.store.entries.value.filter(entry=>entry.contextKey===record.contextKey&&entry.kbId===record.id)
  : props.store.entries.value;
});
</script>
<template>
 <AcornBox v-if="entries.length"><section aria-label="Knowledge base file operations"><AcornStack>
  <article v-for="entry in entries" :key="entry.key" class="kb-file-operation">
   <AcornText size="sm"><p><strong>{{ entry.kbName }}</strong> · {{ entry.fileName }} · {{ entry.targetLabel }}</p></AcornText>
   <template v-if="entry.phase==='pending'"><AcornLoadingIndicator variant="spinner" /><AcornText size="sm"><p>{{ entry.kind==='upload'?'Uploading…':'Removing…' }}</p></AcornText></template>
   <AcornBadge v-else size="sm" :tone="entry.error||entry.readbackError?'warning':'neutral'">{{ entry.phase==='accepted'?(entry.kind==='upload'?'Upload accepted':'Document deletion accepted'):entry.phase==='uncertain'?'Outcome unknown':(entry.kind==='upload'?'Upload rejected':'Document deletion rejected') }}</AcornBadge>
   <AcornText v-if="entry.job" size="sm"><p>{{ entry.job.job_id }} · {{ entry.job.status||'Accepted' }} · {{ entry.job.files_queued }} {{ entry.job.files_queued===1?'file':'files' }} queued</p></AcornText>
   <AcornText v-if="entry.phase==='accepted'" size="sm"><p>{{ entry.confirmed?(entry.kind==='upload'?'Uploaded files confirmed by a fresh read.':'Document absence confirmed by a fresh read.'):'Processing or removal has not been confirmed.' }}</p></AcornText>
   <AcornText v-if="entry.error||entry.readbackError" size="sm" role="alert"><p>{{ entry.error }} {{ entry.readbackError }}</p></AcornText>
   <AcornButton v-if="entry.phase==='accepted'||entry.phase==='uncertain'" variant="secondary" size="sm"><button type="button" :disabled="entry.checking" @click="store.reconcile(entry.key)">Reconcile files</button></AcornButton>
  </article>
 </AcornStack></section></AcornBox>
</template>
<style scoped>.kb-file-operation{display:flex;align-items:center;flex-wrap:wrap;gap:var(--acorn-space-sm)}.kb-file-operation p{overflow-wrap:anywhere}</style>

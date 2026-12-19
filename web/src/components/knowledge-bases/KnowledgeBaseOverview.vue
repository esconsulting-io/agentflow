<script setup lang="ts">
import { computed } from 'vue';
import { AcornBadge, AcornInformationList, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading } from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import type { KnowledgeBaseRecord } from '../../lib/knowledge-bases';
const props = defineProps<{ record: KnowledgeBaseRecord; configurationManaged?:boolean }>();
const statistics = computed(() => [
  ['Files', 'page.files', props.record.processingStats?.totalFiles ?? props.record.files],
  ['Chunks', 'field.count', props.record.processingStats?.totalChunks ?? props.record.chunks],
  ['Average chunk size', 'field.count', props.record.processingStats?.averageChunkSize == null ? 'N/A' : Math.round(props.record.processingStats.averageChunkSize)],
] as const);
const configuration = computed(() => [
  ...(props.configurationManaged ? [] : [['Group', 'field.tags', props.record.group || 'General'], ['Chunk size', 'field.count', props.record.chunkSize ?? '—']] as const),
  ['Vector database', 'field.source', props.record.vectorDatabase || '—'], ['Created', 'field.date', props.record.createdAt ? new Intl.DateTimeFormat('en-US', { month:'short', day:'numeric',year:'numeric',timeZone:'UTC' }).format(new Date(props.record.createdAt)) : '—'],
  ['Visibility', 'field.visibility', props.record.visibility === null ? '—' : props.record.visibility === 'public' ? 'Public' : 'Private'],
] as const);
</script>
<template>
  <AcornStack>
    <AcornInformationList separators="none" value-width="full"><dl><div><dt><span class="information-term"><AppIcon name="field.description" />Description</span></dt><dd class="agent-resource-full-description">{{ record.description || 'No description added' }}</dd></div></dl></AcornInformationList>
    <slot name="availability" />
    <slot name="configuration" />
    <section><AcornHeading size="sm"><h3>Statistics</h3></AcornHeading><AcornInformationList separators="none" value-width="small"><dl><div v-for="[label,icon,value] in statistics" :key="label"><dt><span class="information-term"><AppIcon :name="icon" />{{ label }}</span></dt><dd>{{ value }}</dd></div></dl></AcornInformationList></section>
    <section><AcornHeading size="sm"><h3>{{configurationManaged?'Details':'Configuration'}}</h3></AcornHeading><AcornInformationList separators="none" value-width="full"><dl><div v-for="[label,icon,value] in configuration" :key="label"><dt><span class="information-term"><AppIcon :name="icon" />{{ label }}</span></dt><dd>{{ value }}</dd></div></dl></AcornInformationList></section>
    <AcornInformationList v-if="record.agents.length" separators="none" value-width="full"><dl><div><dt><span class="information-term"><AppIcon name="page.agents" />Used by agents</span></dt><dd><AcornStack direction="inline"><AcornBadge v-for="agent in record.agents" :key="agent" size="sm" data-agent-identity>{{ agent }}</AcornBadge></AcornStack></dd></div></dl></AcornInformationList>
  </AcornStack>
</template>

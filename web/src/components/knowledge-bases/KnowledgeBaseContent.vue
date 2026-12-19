<script setup lang="ts">
import { tableColumns, vResponsiveColumns } from '../tables/responsive-columns';
import CollectionLoadingState from "../tables/CollectionLoadingState.vue";
import {computed,ref} from 'vue';
import {AcornEmptyState,AcornStack,AcornTable} from '@esconsulting-io/acorn-ui-vue';
import type { KnowledgeBaseContentPage } from "../../lib/responses/knowledge-bases.ts";
import {AcornHeading,AcornText} from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import TableRecordIdentity from '../tables/TableRecordIdentity.vue';
import {knowledgeBaseContentExcerpt,knowledgeBaseContentRows,sortKnowledgeBaseContent} from '../../lib/knowledge-base-content';
import type {KnowledgeBaseContentSort} from '../../lib/knowledge-base-content';
const props=defineProps<{page:KnowledgeBaseContentPage|null;loading:boolean}>();
const sort=ref<KnowledgeBaseContentSort>(null),model=computed(()=>knowledgeBaseContentRows(props.page));
const rows=computed(()=>sortKnowledgeBaseContent(model.value.rows,sort.value));
const columns=[{field:'source',label:'Source'},{field:'chunk',label:'Chunk'},{field:'content',label:'Content'}] as const;
function sortBy(field:NonNullable<KnowledgeBaseContentSort>['field']){if(props.loading)return;sort.value=sort.value?.field!==field?{field,direction:'asc'}:sort.value.direction==='asc'?{field,direction:'desc'}:null;}
</script>
<template>
 <AcornStack><div class="kb-content-header"><AcornHeading size="sm"><h3>Document chunks</h3></AcornHeading><AcornText v-if="!loading&&!model.error" size="sm"><p>{{ model.rows.length }} {{ model.rows.length===1?'chunk':'chunks' }} on this page</p></AcornText></div>
 <AcornText v-if="model.error&&!loading" size="sm" role="alert"><p>{{ model.error }}</p></AcornText>
 <AcornTable identity-size="compact" v-else row-dividers="header-only"><table v-responsive-columns="tableColumns.knowledgeContent" aria-label="Knowledge base content" class="kb-content-table"><colgroup><col class="kb-content-source"><col class="kb-content-index"><col></colgroup>
  <thead><tr><th v-for="column in columns" :key="column.field" scope="col" :data-acorn-table-numeric="column.field==='chunk' ? '' : undefined" :aria-sort="sort?.field===column.field?(sort.direction==='asc'?'ascending':'descending'):'none'"><button type="button" data-acorn-table-header-action :disabled="loading" @click="sortBy(column.field)">{{ column.label }}<AppIcon :name="sort?.field===column.field ? sort.direction==='asc' ? 'action.sort-asc' : 'action.sort-desc' : 'action.sort'" /></button></th></tr></thead>
  <tbody :aria-busy="loading?'true':undefined"><tr v-if="loading"><td colspan="3"><CollectionLoadingState message="Loading content chunks…" /></td></tr>
   <tr v-else-if="!rows.length"><td colspan="3"><AcornEmptyState :value="{ heading: 'No content chunks found.', headingLevel: 4 }" /></td></tr>
   <tr v-for="row in loading?[]:rows" :key="row.id"><th scope="row"><TableRecordIdentity :name="row.source||'Document'" icon="page.files" /></th><td data-acorn-table-numeric>{{ row.chunk??'—' }}</td><td :title="row.content"><span class="kb-content-excerpt" data-acorn-table-description>{{ knowledgeBaseContentExcerpt(row.content) }}</span></td></tr>
  </tbody>
 </table></AcornTable></AcornStack>
</template>
<style scoped>.kb-content-header{display:flex;align-items:center;flex-wrap:wrap;justify-content:space-between;gap:var(--acorn-space-sm)}.kb-content-table{min-inline-size:640px}.kb-content-source{inline-size:25%}.kb-content-index{inline-size:12%}.kb-content-excerpt{display:block;max-inline-size:36rem}</style>

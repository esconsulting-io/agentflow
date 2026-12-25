<script setup lang="ts">
import { tableColumns, vResponsiveColumns } from '../tables/responsive-columns';
import CollectionLoadingState from "../tables/CollectionLoadingState.vue";
import {computed,ref,watch} from 'vue';
import {AcornButton,AcornCollection,AcornConfirmationDialog,AcornEmptyState,AcornTable} from '@es-agentflow/acorn-ui-vue';
import type {CollectionActionRequestDetail,CollectionQueryRequestDetail,CollectionValue,ConfirmationDialogActionDetail} from '@es-agentflow/acorn-ui-vue';
import type { KnowledgeBaseFile } from "../../lib/responses/knowledge-bases.ts";
import {AcornHeading,AcornText} from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import FileDropDialog from '../FileDropDialog.vue';
import TableRecordIdentity from '../tables/TableRecordIdentity.vue';
import TableRowActions from '../tables/TableRowActions.vue';
import {knowledgeBaseFileOperationBusy,knowledgeBaseFileRows,visibleKnowledgeBaseFiles} from '../../lib/knowledge-base-files';
import type {KnowledgeBaseFileOperation,KnowledgeBaseFileRow,KnowledgeBaseFileSort} from '../../lib/knowledge-base-files';
import type {KnowledgeBaseRecord} from '../../lib/knowledge-bases';
const props=defineProps<{record:KnowledgeBaseRecord;files:readonly KnowledgeBaseFile[];loading:boolean;canUpload:boolean;canDelete:boolean;canPreview:boolean;operations:readonly KnowledgeBaseFileOperation[];mutationBlocked?:boolean}>();
const emit=defineEmits<{upload:[files:readonly File[]];remove:[file:KnowledgeBaseFileRow];preview:[file:KnowledgeBaseFileRow,source:HTMLElement|null]}>();
const query=ref(''),sort=ref<KnowledgeBaseFileSort>(null);
const uploadOpen=ref(false),uploadReturn=ref<HTMLElement|null>(null);
const uploadBusy=computed(()=>props.mutationBlocked||knowledgeBaseFileOperationBusy(props.operations.find(entry=>entry.kind==='upload')));
const uploadDisabled=computed(()=>props.loading||uploadBusy.value||!props.canUpload);
watch([()=>props.record.id,uploadDisabled],()=>{uploadOpen.value=false;});
const rows=computed(()=>visibleKnowledgeBaseFiles(knowledgeBaseFileRows(props.files,props.record),query.value,sort.value));
const columns=[{field:'name',label:'Name'},{field:'knowledgeBase',label:'Knowledge Base'},{field:'type',label:'Type'},{field:'updated',label:'Updated'}] as const;
const collection=computed<CollectionValue>(()=>({title:'Files',headingLevel:3,search:{query:query.value,label:'Search files'},primaryAction:{id:'upload',label:'Upload',disabled:uploadDisabled.value}}));
function action(event:CustomEvent<CollectionActionRequestDetail>){
 if(event.detail.id!=='upload'||uploadDisabled.value)return;
 const host=event.currentTarget as HTMLElement;
 const source=host.shadowRoot?.activeElement??document.activeElement;
 uploadReturn.value=source instanceof HTMLElement?source:null;
 uploadOpen.value=true;
}
function choose(files:readonly File[]){
 if(!uploadOpen.value||uploadDisabled.value)return;
 uploadOpen.value=false;
 emit('upload',files);
}
function sortBy(field:NonNullable<KnowledgeBaseFileSort>['field']){if(props.loading)return;sort.value=sort.value?.field!==field?{field,direction:'asc'}:sort.value.direction==='asc'?{field,direction:'desc'}:null;}
function rowClick(row:KnowledgeBaseFileRow,event:MouseEvent){if((event.target as Element).closest('button,a,input,select,textarea')||!props.canPreview||!row.documentId&&!row.path)return;emit('preview',row,(event.currentTarget as HTMLElement).querySelector('button[data-acorn-table-identity]'));}
const removeBusy=(row:KnowledgeBaseFileRow)=>knowledgeBaseFileOperationBusy(props.operations.find(entry=>entry.kind==='delete'&&entry.documentId===row.documentId));

const pendingRemove=ref<KnowledgeBaseFileRow|null>(null),removeOpen=ref(false),removeReturn=ref<HTMLElement|null>(null),removeFinalFocus=ref<HTMLElement|null>(null);
let removeRecordId:string|null=null;
function deleteReason(row:KnowledgeBaseFileRow):string|null {
 if(props.loading)return 'Wait for the files to finish loading.';
 if(props.mutationBlocked)return 'Another file operation needs completion or review.';
 if(!props.canDelete)return 'File removal is unavailable in this workspace.';
 if(!row.documentId)return 'This file can’t be removed here.';
 if(!row.generation)return 'Source generation is unavailable. Reload the details before deleting.';
 if(removeBusy(row))return 'Deletion is in progress.';
 return null;
}
function requestRemove(row:KnowledgeBaseFileRow,source:HTMLButtonElement) {
 if(deleteReason(row))return;
 pendingRemove.value=row;removeRecordId=props.record.id;removeReturn.value=source;removeFinalFocus.value=source;removeOpen.value=true;
}
function decideRemove(event:CustomEvent<ConfirmationDialogActionDetail>) {
 if(!removeOpen.value)return;
 const row=pendingRemove.value;
 if(event.detail.action==='confirm'&&row&&removeRecordId===props.record.id&&!deleteReason(row)){
  removeFinalFocus.value=removeReturn.value?.closest('table')??null;
  emit('remove',row);
 }else removeFinalFocus.value=removeReturn.value;
 removeOpen.value=false;
}
</script>
<template>
 <fieldset class="kb-files-controls" :disabled="loading"><legend class="sr-only">Knowledge base files</legend>
 <AcornCollection :value="collection" @collection-query-request="query=($event as CustomEvent<CollectionQueryRequestDetail>).detail.query" @collection-clear-request="query=''" @collection-action-request="action">
  <AcornTable identity-size="compact" row-dividers="header-only"><table v-responsive-columns="tableColumns.knowledgeFiles" aria-label="Knowledge base files" class="kb-files-table" tabindex="-1"><colgroup><col class="kb-file-name"><col class="kb-file-kb"><col class="kb-file-type"><col class="kb-file-updated"><col></colgroup>
   <thead><tr><th v-for="column in columns" :key="column.field" scope="col" :aria-sort="sort?.field===column.field?(sort.direction==='asc'?'ascending':'descending'):'none'"><button type="button" data-acorn-table-header-action :disabled="loading" @click="sortBy(column.field)">{{ column.label }}<AppIcon :name="sort?.field===column.field ? sort.direction==='asc' ? 'action.sort-asc' : 'action.sort-desc' : 'action.sort'" /></button></th><th scope="col" data-acorn-table-actions><span class="sr-only">Actions</span></th></tr></thead>
   <tbody :aria-busy="loading?'true':undefined">
    <tr v-if="loading"><td colspan="5"><CollectionLoadingState message="Loading files…" /></td></tr>
    <tr v-else-if="!rows.length"><td colspan="5"><AcornEmptyState :value="{ heading: query.trim()?'No files match your search.':'No files found.', headingLevel: 4 }" /></td></tr>
    <!-- eslint-disable-next-line acorn/no-click-only-element -- TableRecordIdentity renders a named native preview button; source lint cannot inspect that component's template. -->
    <tr v-for="row in loading?[]:rows" :key="row.id" :data-acorn-table-clickable="canPreview&&(row.documentId||row.path)?'':undefined" @click="rowClick(row,$event)">
     <th scope="row" :aria-label="row.name"><TableRecordIdentity :name="row.name" icon="page.files" :action-label="'Preview '+row.name" :disabled="!canPreview||!row.documentId&&!row.path" @activate="emit('preview',row,$event.currentTarget as HTMLButtonElement)" /></th>
     <td>{{ row.knowledgeBase }}</td><td>{{ row.type }}</td><td>{{ row.updated }}</td>
     <td data-acorn-table-actions><TableRowActions :name="row.name" :actions="[{id:'delete',label:'Delete',icon:'action.remove',accessibleLabel:'Delete '+row.name,destructive:true,disabled:Boolean(deleteReason(row)),reason:deleteReason(row)}]" @select="(_action,source)=>requestRemove(row,source)" /></td>
    </tr>
   </tbody>
  </table></AcornTable>
 </AcornCollection>
 </fieldset>
 <FileDropDialog :open="uploadOpen && !uploadDisabled" :title="`Upload files to ${record.name}`" description="Drop files here to start uploading immediately." :return-focus="uploadReturn" @close="uploadOpen=false" @select="choose" />
 <Teleport to="body"><AcornConfirmationDialog v-if="pendingRemove" :open="removeOpen" :final-focus-element="removeFinalFocus" @confirmation-action="decideRemove">
  <section data-acorn-confirmation-dialog-content>
   <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Delete file?</h2></AcornHeading></header>
   <div data-acorn-confirmation-dialog-body><AcornText size="sm"><p data-acorn-confirmation-dialog-message>Delete {{ pendingRemove.name }} from this knowledge base? This action cannot be undone.</p></AcornText></div>
   <footer class="kb-file-delete-actions"><AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton><AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Delete file</button></AcornButton></footer>
  </section>
 </AcornConfirmationDialog></Teleport>
</template>
<style scoped>.kb-files-controls{display:contents}.kb-files-table{min-inline-size:720px}.kb-file-name{inline-size:38%}.kb-file-kb{inline-size:22%}.kb-file-type,.kb-file-updated{inline-size:20%}.kb-file-delete-actions{display:flex;justify-content:flex-end;gap:var(--acorn-space-sm)}
.kb-files-table[data-responsive-table-measuring] th[scope="row"] { min-inline-size: 11rem; }
</style>

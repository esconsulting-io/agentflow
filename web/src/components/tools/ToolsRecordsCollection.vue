<script setup lang="ts">
import { tableColumns, vResponsiveColumns } from '../tables/responsive-columns';
import CollectionLoadingAnnouncement from "../tables/CollectionLoadingAnnouncement.vue";
import CollectionLoadingState from "../tables/CollectionLoadingState.vue";
import {computed,ref,useId} from 'vue';
import {AcornTooltip,AcornBadge,AcornButton,AcornCollection,AcornDataTable,AcornMenu,AcornMenuItem,AcornTable} from '@es-agentflow/acorn-ui-vue';
import type {AcornCollectionRef,AcornDataTableInstance,DataTableColumn,DataTableValue,CollectionValue,CollectionRowActivateRequestDetail,MenuSelectDetail} from '@es-agentflow/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import TableRecordIdentity from '../tables/TableRecordIdentity.vue';
import {catalogColumns,toolsSections} from '../../lib/tools-catalog';
import type {CatalogField,CatalogRow,ToolsSection} from '../../lib/tools-catalog';
const props=defineProps<{section:Exclude<ToolsSection,'tools'>;titleActions:HTMLElement|null;rows:readonly CatalogRow[];query:string;state:'idle'|'loading'|'ready'|'error';sortField:CatalogField;direction:'asc'|'desc';canAdd:boolean;addDisabledReason?:string;refreshing:boolean;recovery:boolean;unavailable:boolean;catalogAvailable?:boolean;customUnavailableReason?:string}>();
const emit=defineEmits<{query:[value:string];sort:[field:CatalogField,direction:'asc'|'desc'];retry:[];refresh:[];open:[row:CatalogRow|null,source:HTMLButtonElement,fallback:HTMLInputElement|null];openIntegrationRow:[row:CatalogRow,source:HTMLTableRowElement];catalog:[source:HTMLButtonElement,fallback:HTMLInputElement|null]}>();
const collection=ref<AcornCollectionRef|null>(null);
const definition=computed(()=>toolsSections.find(section=>section.id===props.section)!);
const label=computed(()=>props.section==='mcp-servers'?'MCPs':'integrations');
const loading=computed(()=>!props.unavailable&&(props.state==='idle'||props.state==='loading'));
const loadingMessage=computed(()=>`Loading ${label.value}…`);
const value=computed<CollectionValue>(()=>({title:definition.value.label,placement:'embedded',header:'hidden',headingLevel:1,search:{query:props.query,label:'Search '+label.value},
 result:props.unavailable?{state:'empty',heading:'Integration catalog is unavailable in this workspace.'}:props.state==='error'?{state:'error',heading:'Couldn’t load '+label.value,description:'Try loading the list again.',action:{id:'retry',label:'Retry'}}:loading.value?{state:'ready'}:!props.rows.length?{state:props.query.trim()?'no-results':'empty',heading:props.query.trim()?'No matching '+label.value:definition.value.empty,description:props.query.trim()?'Try a different search.':definition.value.description,...(props.query.trim()?{action:{id:'clear',label:'Show all '+label.value}}:{})}:{state:'ready'}
}));
const addButton = ref<HTMLButtonElement | null>(null);
const catalogHelp=useId(),customHelp=useId();
const customReason=computed(()=>!props.canAdd?props.customUnavailableReason||'Custom MCP creation is unavailable in this workspace.':props.state!=='ready'?'Load saved MCPs before adding a custom server.':'');
const addReason = computed(() => {
  if (props.section === 'mcp-servers' && props.catalogAvailable) return '';
  if (!props.canAdd) return props.addDisabledReason ?? `This workspace has read-only ${label.value} settings.`;
  return props.state === 'ready' ? '' : `Wait for ${label.value} to load.`;
});
function addIntegration(source: MouseEvent) {
  if (addReason.value || !(source.currentTarget instanceof HTMLButtonElement)) return;
  emit('open', null, source.currentTarget, search());
}
function addMcp(event:CustomEvent<MenuSelectDetail>){
 const source=addButton.value;if(!source||props.section!=='mcp-servers')return;
 if(event.detail.value==='catalog'&&props.catalogAvailable)emit('catalog',source,search());
 else if(event.detail.value==='custom'&&!customReason.value)emit('open',null,source,search());
}
function actionable(row:CatalogRow){return props.section==='integrations'||Boolean(row.mcpInfo);}
function search(){return collection.value?.element?.querySelector<HTMLInputElement>('input[role="searchbox"]')??null;}
function action(event: CustomEvent<{id:string}>) {
  if (event.detail.id === 'retry') emit('retry');
  else if (event.detail.id === 'clear') emit('query', '');
}
function openRow(event:CustomEvent<CollectionRowActivateRequestDetail>){
 const row=props.rows.find(candidate=>candidate.id===event.detail.id);
 const source=event.detail.row.querySelector<HTMLButtonElement>('button[data-acorn-table-identity]');
 if(row&&actionable(row)&&source)emit('open',row,source,search());
}
function tone(value:unknown){return ['Active','Passed','Installed','Passed this session'].includes(String(value))?'success':['Failed','Failed this session'].includes(String(value))?'danger':'neutral';}
function openIntegrationRow(event:Event){const request=event as CustomEvent<{id:string;row:HTMLTableRowElement}>;const row=props.rows.find(row=>row.id===request.detail.id);if(row){request.preventDefault();emit('openIntegrationRow',row,request.detail.row);}}
const IntegrationTable=AcornDataTable as new()=>AcornDataTableInstance<CatalogRow>;
const integrationColumns:DataTableColumn<CatalogRow>[]=[
 {id:'name',label:'Integration',value:row=>row.name,identity:true,sortable:true,minWidth:'8rem',responsivePriority:'primary'},
 {id:'description',label:'Description',value:row=>row.description||'—',minWidth:'12rem',responsivePriority:'tertiary'},
 {id:'installation',label:'Installation',value:row=>row.installation??'—',sortable:true,minWidth:'8rem',width:'1%',responsivePriority:'tertiary'},
 {id:'credentials',label:'Credentials',value:row=>row.credentials??'—',minWidth:'8rem',width:'1%',responsivePriority:'secondary'},
 {id:'connection',label:'Connection test',value:row=>row.connection??'Not tested',sortable:true,minWidth:'8.5rem',width:'1%',responsivePriority:'primary'},
];
const integrationTableValue=computed<DataTableValue<CatalogRow>>(()=>({label:'Integrations',rows:loading.value?[]:props.rows,rowKey:row=>row.id,columns:integrationColumns,sort:{columnId:props.sortField,direction:props.direction},responsive:'priority',identitySize:'compact',captionVisibility:'visually-hidden',rowActivation:'request',rowDividers:'header-only',result:loading.value?{status:'loading',message:loadingMessage.value}:{status:'ready'}}));
defineExpose({ search, focusSearch: () => collection.value?.element?.focus({ preventScroll: true }) });
</script>
<template>
 <Teleport v-if="titleActions" :to="titleActions">
  <AcornMenu v-if="section === 'mcp-servers'" label="Add MCP" placement="bottom-end" @menu-select="addMcp">
   <AcornTooltip><AcornButton variant="primary"><button ref="addButton" type="button" data-acorn-menu-trigger :aria-disabled="addReason ? 'true' : undefined">Add MCP<AppIcon name="action.dropdown" data-acorn-button-icon="end"/></button></AcornButton><template #content><span>{{ addReason }}</span></template></AcornTooltip>
   <div data-acorn-menu-content hidden>
    <AcornMenuItem value="catalog" aria-label="From catalog" :disabled="!catalogAvailable" :aria-describedby="!catalogAvailable?catalogHelp:undefined"><AppIcon name="action.catalog"/><span>From catalog<AcornText v-if="!catalogAvailable" size="sm" tone="secondary"><span :id="catalogHelp">The MCP catalog is unavailable in this workspace.</span></AcornText></span></AcornMenuItem>
    <AcornMenuItem value="custom" aria-label="Custom" :disabled="Boolean(customReason)" :aria-describedby="customReason?customHelp:undefined"><AppIcon name="action.edit"/><span>Custom<AcornText v-if="customReason" size="sm" tone="secondary"><span :id="customHelp">{{customReason}}</span></AcornText></span></AcornMenuItem>
   </div>
  </AcornMenu>
  <AcornTooltip v-else>
   <AcornButton variant="primary">
    <button type="button" :aria-disabled="addReason ? 'true' : undefined" @click="addIntegration">{{ definition.add }}</button>
   </AcornButton>
   <template #content><span>{{ addReason }}</span></template>
  </AcornTooltip>
 </Teleport>
 <AcornCollection ref="collection" :value="value" @collection-query-request="emit('query',$event.detail.query)" @collection-clear-request="emit('query','')" @collection-action-request="action" @collection-row-activate-request="openRow">
  <!-- eslint-disable-next-line acorn/require-native-collection-filters -- This slot contains workspace notices and saved-state recovery. Neither filters rows. -->
  <template #filters>
   <slot name="workspace-controls"/>
   <AcornButton v-if="recovery" variant="secondary" :loading="refreshing">
    <button type="button" :disabled="refreshing || state === 'loading' || state === 'idle'" @click="emit('refresh')">Check saved state</button>
   </AcornButton>
  </template>
  <IntegrationTable v-if="section==='integrations'" :value="integrationTableValue" @data-table-row-activate-request="openIntegrationRow" @data-table-sort-request="$event.detail&&emit('sort',$event.detail.columnId as CatalogField,$event.detail.direction)">
   <template #header="{column,sort:activeSort,requestSort}"><button v-if="column.sortable" type="button" data-acorn-table-header-action :disabled="state!=='ready'" @click="requestSort(activeSort?.columnId===column.id&&activeSort.direction==='asc'?'desc':'asc')">{{column.label}}<AppIcon :name="activeSort?.columnId===column.id?activeSort.direction==='asc'?'action.sort-asc':'action.sort-desc':'action.sort'"/></button><span v-else>{{column.label}}</span></template>
   <template #cell="{row,columnId,value}">
    <TableRecordIdentity v-if="columnId==='name'" :id="'integration-manage-'+row.id" :name="row.name" icon="page.tools" :record-icon="row" :action-label="'View '+row.name" @activate="emit('open',row,$event.currentTarget as HTMLButtonElement,search())"/>
    <AcornText v-else-if="columnId==='description'" class="tools-table-description" :max-lines="2" expandable expansion="tooltip"><span data-acorn-table-description>{{value}}</span></AcornText>
    <AcornBadge v-else :tone="tone(value)" size="sm">{{value}}</AcornBadge>
   </template>
   <template #state="{kind,message}"><CollectionLoadingState v-if="kind==='loading'" :message="message" /></template>
  </IntegrationTable>
  <AcornTable v-else identity-size="compact"><table v-responsive-columns="tableColumns.mcpServers" class="tools-table" :aria-label="definition.label" :aria-busy="loading">
   <thead><tr><th v-for="column in catalogColumns[section]" :key="column.field" scope="col" :data-acorn-table-numeric="column.kind==='number'?'':undefined" :aria-sort="column.sortable?(sortField===column.field?(direction==='asc'?'ascending':'descending'):'none'):undefined"><button v-if="column.sortable" type="button" data-acorn-table-header-action :disabled="loading" @click="emit('sort',column.field,sortField===column.field&&direction==='asc'?'desc':'asc')">{{column.label}}<AppIcon :name="sortField===column.field?(direction==='asc'?'action.sort-asc':'action.sort-desc'):'action.sort'"/></button><template v-else>{{column.label}}</template></th></tr></thead>
   <tbody><tr v-if="loading"><td :colspan="catalogColumns[section].length"><CollectionLoadingState decorative :message="loadingMessage" /></td></tr><tr v-for="row in loading?[]:rows" :key="row.id" :data-acorn-collection-row="actionable(row)?row.id:undefined"><component :is="column.field==='name'?'th':'td'" v-for="column in catalogColumns[section]" :key="column.field" :scope="column.field==='name'?'row':undefined" :class="'tools-cell-'+column.field" :data-acorn-table-numeric="column.kind==='number'?'':undefined">
    <TableRecordIdentity v-if="column.field==='name'" :id="(section==='mcp-servers'?'mcp':'integration')+'-manage-'+row.id" :name="row.name" icon="page.tools" :record-icon="row" :action-label="actionable(row)?(section==='mcp-servers'?'Manage ':'View ')+row.name:undefined" @activate="emit('open',row,$event.currentTarget as HTMLButtonElement,search())"/>
    <AcornText v-else-if="column.field==='description'" class="tools-table-description" :max-lines="2" expandable expansion="tooltip"><span data-acorn-table-description>{{row.description||'—'}}</span></AcornText>
    <AcornBadge v-else-if="column.kind==='state'" :tone="tone(row[column.field])" size="sm">{{row[column.field]}}</AcornBadge><span v-else-if="column.kind==='number'">{{row[column.field]??'—'}}</span><template v-else>{{row[column.field]??'—'}}</template>
   </component></tr></tbody>
  </table></AcornTable>
 </AcornCollection>
 <CollectionLoadingAnnouncement v-if="section==='mcp-servers'" :loading="loading" :message="loadingMessage" />
</template>

<script setup lang="ts">
import CollectionLoadingState from "../tables/CollectionLoadingState.vue";
import {computed,ref} from 'vue';
import {AcornBadge,AcornCollection,AcornDataTable,AcornSwitch} from '@esconsulting-io/acorn-ui-vue';
import type {AcornDataTableInstance,CollectionActionRequestDetail,CollectionValue,DataTableColumn,DataTableValue,FilterSetChangeDetail} from '@esconsulting-io/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import TableRecordIdentity from '../tables/TableRecordIdentity.vue';
import {artifactLabel,artifactSource,artifactDisplayMode} from '../../lib/artifacts';
import type {ArtifactTypeRecord} from '../../lib/artifacts';
import {availabilityFilter,choiceFilter,emptyFilters,filterChoices,matchesAvailability} from '../../lib/collection-filters';
const props=defineProps<{types:ArtifactTypeRecord[];state:'loading'|'ready'|'error';canCreate:boolean;canSetAvailability?:boolean;availabilityBusy?:boolean;errorMessage?:string;panelOpen?:boolean}>();
const emit=defineEmits<{retry:[];create:[];select:[type:ArtifactTypeRecord,source:HTMLButtonElement];availability:[type:ArtifactTypeRecord,available:boolean,source:HTMLInputElement]}>();
const query=ref('');
const filters=ref(emptyFilters);
const displayModes=computed(()=>[...new Set([
  ...props.types.map(artifactDisplayMode),
  ...filterChoices(filters.value,'display'),
])].sort((a,b)=>a.localeCompare(b)));
const filterFields=computed(()=>[
  ...(displayModes.value.length ? [choiceFilter('display','Display mode',displayModes.value.map(mode=>({
    id:mode,label:mode==='—'?'Not specified':mode,
  })),{multiple:true})] : []),
  choiceFilter('source','Source',[{id:'System',label:'System'},{id:'User',label:'User'}],{multiple:true}),
  availabilityFilter,
]);
const collectionElement=ref<InstanceType<typeof AcornCollection>|null>(null);
defineExpose({focusCollection:()=>collectionElement.value?.element?.focusHeading({preventScroll:true})});
const rows=computed(()=>{
  const search=query.value.trim().toLowerCase();
  const modes=filterChoices(filters.value,'display');
  const sources=filterChoices(filters.value,'source');
  const availability=filterChoices(filters.value,'availability');
  return props.types.filter(type=>{
    const source=artifactSource(type);
    return (!modes.length||modes.includes(artifactDisplayMode(type))) &&
      (!sources.length||sources.includes(source)) &&
      matchesAvailability(type.available,availability) &&
      [artifactLabel(type),type.name,type.description??'',type.display_mode??'',source].join(' ').toLowerCase().includes(search);
  });
});
const result=computed<CollectionValue['result']>(()=>{
  if(props.state==='loading')return {state:'ready'};
  if(props.state==='error')return {
    state:'error',heading:props.errorMessage||'Couldn’t load artifact types.',
    description:'Try loading the artifact catalog again.',action:{id:'retry',label:'Retry loading artifact types'},
  };
  if(!props.types.length)return {
    state:'empty',heading:'No artifact types registered',description:'Register an artifact type to make it available to agents.',
  };
  if(!rows.value.length)return {
    state:'no-results',heading:'No matching artifact types',
    description:filters.value.items.length?'Try a different search or clear your filters.':'Adjust your search to broaden the results.',
  };
  return {state:'ready'};
});
const collection=computed<CollectionValue>(()=>({title:'Artifacts',headingLevel:2,
 search:{query:query.value,label:'Search artifact types',size:'md',disabled:props.state!=='ready'},
 filterSet:{fields:filterFields.value,value:filters.value,label:'Filter artifact types',disabled:props.state!=='ready'},
 primaryAction:{id:'create',label:'New artifact',disabled:props.state!=='ready'||!props.canCreate||props.panelOpen,disabledReason:!props.canCreate?'Artifact creation is unavailable in this workspace.':undefined},
 result:result.value,
}));
const columns:DataTableColumn<ArtifactTypeRecord>[]=[
 {id:'name',label:'Name',value:artifactLabel,identity:true,minWidth:'10rem',responsivePriority:'primary'},
 {id:'description',label:'Description',value:t=>t.description??'—',minWidth:'16rem',responsivePriority:'secondary'},
 {id:'display',label:'Display mode',value:artifactDisplayMode,minWidth:'7rem',responsivePriority:'tertiary'},
 {id:'source',label:'Source',value:artifactSource,minWidth:'5rem',responsivePriority:'secondary'},
 {id:'availability',label:'Available',value:t=>t.available?'Available':'Unavailable',minWidth:'7rem',responsivePriority:'primary'},
];
const TypesTable=AcornDataTable as new()=>AcornDataTableInstance<ArtifactTypeRecord>;
const table=computed<DataTableValue<ArtifactTypeRecord>>(()=>({label:'Artifact types', identitySize: 'compact',rows:props.state==='ready'?rows.value:[],rowKey:t=>t.id,columns,captionVisibility: 'visually-hidden',responsive:'priority',priorityOverflow:'scroll',rowActivation:true,rowDividers:'header-only',result:props.state==='loading'?{status:'loading',message:'Loading artifact types…'}:{status:'ready'}}));
function changeFilters(event:CustomEvent<FilterSetChangeDetail>){
  if(event.detail.validation.valid)filters.value=event.detail.value;
}
function clearFilters(){
  filters.value=emptyFilters;
  query.value='';
}
function action(event:CustomEvent<CollectionActionRequestDetail>){if(event.detail.id==='retry')emit('retry');else if(event.detail.id==='create'&&props.canCreate&&props.state==='ready'&&!props.panelOpen)emit('create');}
function availability(type:ArtifactTypeRecord,event:Event){const input=event.target as HTMLInputElement;input.checked=type.available;if(props.canSetAvailability&&!props.availabilityBusy)emit('availability',type,!type.available,input);}
</script>
<template>
 <AcornCollection ref="collectionElement" :value="collection" aria-label="Registered artifact types" :role="state==='error'?'alert':'region'" @collection-action-request="action" @collection-query-request="query=$event.detail.query" @collection-filter-change-request="changeFilters" @collection-clear-request="clearFilters">
  <TypesTable :value="table"><template #cell="{row,columnId,value}">
   <TableRecordIdentity v-if="columnId==='name'" :name="artifactLabel(row)" :description="row.description??''" icon="page.artifacts" :record-icon="row" :action-label="`View ${artifactLabel(row)} details`" @activate="emit('select',row,$event.currentTarget as HTMLButtonElement)" />
   <AcornBadge v-else-if="columnId==='source'" :tone="value==='User'?'info':'neutral'" size="sm">{{value}}</AcornBadge>
   <template v-else-if="columnId==='availability'"><AcornSwitch v-if="canSetAvailability" size="sm" @click.stop><input :id="'artifact-availability-'+row.id" type="checkbox" role="switch" :aria-label="`Make ${artifactLabel(row)} available`" :checked="row.available" :disabled="availabilityBusy" @change="availability(row,$event)"/></AcornSwitch><AcornBadge v-else :tone="row.available?'success':'neutral'" size="sm">{{value}}</AcornBadge></template>
   <span v-else-if="columnId==='description'" class="artifact-type-description-text" data-acorn-table-description>{{ value }}</span>
   <AcornText v-else>{{ value }}</AcornText>
  </template><template #state="{kind,message}"><CollectionLoadingState v-if="kind==='loading'" :message="message" /></template></TypesTable>
 </AcornCollection>
</template>
<style scoped>
.artifact-type-description-text { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; line-clamp: 2; overflow: hidden; max-inline-size: 28rem; }
</style>

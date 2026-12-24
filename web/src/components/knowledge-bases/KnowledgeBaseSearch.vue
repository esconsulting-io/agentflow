<script setup lang="ts">
import ReadFailureAlert from "../ReadFailureAlert.vue";
import {computed,ref,shallowRef} from 'vue';
import {AcornBadge,AcornButton,AcornConfigurationForm,AcornDisclosure,AcornEmptyState,AcornForm,AcornFormField,AcornInlineAlert,AcornInput,AcornStack} from '@es-agentflow/acorn-ui-vue';
import type {ConfigurationChangeDetail,ConfigurationFormConfiguration,DisclosureToggleDetail} from '@es-agentflow/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import LoadingStatus from '../LoadingStatus.vue';
import {knowledgeBaseSearchCustom,knowledgeBaseSearchGroups,knowledgeBaseSearchNumber} from '../../lib/knowledge-base-search';
import type {KnowledgeBaseSearch,KnowledgeBaseSearchOptions} from '../../lib/knowledge-base-search';
const props=defineProps<{state:KnowledgeBaseSearch;available:boolean}>();
const emit=defineEmits<{run:[options:KnowledgeBaseSearchOptions];retry:[]}>();
const options=computed(()=>props.state.options.value),expanded=ref(false);
const busy=computed(()=>props.state.phase.value==='loading'),custom=computed(()=>knowledgeBaseSearchCustom(options.value));
const typeConfiguration=shallowRef<ConfigurationFormConfiguration>({fields:[{key:'searchType',kind:'select',label:'Search type',options:[{value:'semantic',label:'Semantic'},{value:'keyword',label:'Keyword'},{value:'hybrid',label:'Hybrid'}]}],values:{searchType:options.value.searchType},defaults:{searchType:'hybrid'}});
function advancedConfiguration():ConfigurationFormConfiguration{return{fields:[{key:'surrounding',kind:'boolean',label:'Include surrounding chunks'},{key:'fieldWeighting',kind:'boolean',label:'Enable field weighting'},{key:'rerank',kind:'boolean',label:'Enable reranking'}],values:{surrounding:options.value.surrounding,fieldWeighting:options.value.fieldWeighting,rerank:options.value.rerank},defaults:{surrounding:false,fieldWeighting:false,rerank:false}};}
const advanced=shallowRef(advancedConfiguration());
const help=computed(()=>options.value.searchType==='keyword'?'Keyword search ignores the similarity threshold.':options.value.searchType==='semantic'?'Semantic search applies a cosine similarity threshold.':'Hybrid search applies the threshold to its semantic branch.');
function settings(detail:ConfigurationChangeDetail){
 const next={...options.value};
 const searchType=detail.values.searchType;
 if(!busy.value&&(searchType==='semantic'||searchType==='keyword'||searchType==='hybrid'))next.searchType=searchType;
 for(const key of ['surrounding','fieldWeighting','rerank'] as const){
  const value=detail.values[key];
  if(typeof value==='boolean')next[key]=value;
 }
 props.state.visibleOptions(next);
}
function numeric(key:'topK'|'threshold'|'alpha'|'rrfK'|'neighbors',event:Event){
 const input=event.target as HTMLInputElement;
 props.state.visibleOptions({...options.value,[key]:knowledgeBaseSearchNumber(input.value,options.value[key],input.validity.badInput)});
}
function disclosure(event:CustomEvent<DisclosureToggleDetail>){if(event.detail.open)advanced.value=advancedConfiguration();expanded.value=event.detail.open;}
const groups=computed(()=>props.state.response.value?knowledgeBaseSearchGroups(props.state.response.value):[]);
const metadata=computed(()=>props.state.response.value?.search_metadata);
const partial=computed(()=>props.state.phase.value==='incomplete'&&!props.state.previous.value);
const attemptedQuery = computed(() => props.state.attempted.value?.payload.query ?? '');
const failureMessage = computed(() => {
  const error = props.state.error.value ?? '';
  return props.state.phase.value === 'error' ? `Couldn’t search for “${attemptedQuery.value}”. ${error}` : `Search for “${attemptedQuery.value}” returned an incomplete response. ${error.replace(/^Retrieval incomplete\.\s*/, '')}`;
});
</script>
<template>
 <section aria-label="Retrieval preview"><AcornStack>
  <AcornForm layout="vertical" control-size="sm"><form aria-label="Retrieval search" @submit.prevent="emit('run',{...options})"><AcornStack>
   <fieldset :disabled="busy" class="kb-search-controls"><legend class="sr-only">Retrieval query</legend><AcornStack>
    <AcornInput><AcornFormField label="Query"><input type="text" name="query" :value="state.query.value" @input="!busy&&(state.query.value=($event.target as HTMLInputElement).value)"></AcornFormField></AcornInput>
    <AcornConfigurationForm :configuration="typeConfiguration" mode="edit" @configuration-change="settings" />
    <div class="kb-search-numbers">
     <AcornInput><AcornFormField label="Max Results"><input type="number" name="topK" min="1" max="100" step="1" :value="options.topK??''" @input="numeric('topK',$event)"></AcornFormField></AcornInput>
     <AcornInput><AcornFormField label="Similarity Threshold" :help-text="help"><input type="number" name="threshold" min="0" max="1" step="0.1" :value="options.threshold??''" @input="numeric('threshold',$event)"></AcornFormField></AcornInput>
    </div>
   </AcornStack></fieldset>
   <AcornDisclosure label="Advanced Search Options" :open="expanded" @disclosure-toggle="disclosure"><AcornBadge v-if="custom" slot="trailing" size="sm">Custom</AcornBadge><AcornStack v-if="expanded">
    <div v-if="options.searchType==='hybrid'" class="kb-search-numbers">
     <AcornInput><AcornFormField label="Alpha"><input type="number" name="alpha" min="0" max="1" step="0.1" :value="options.alpha??''" @input="numeric('alpha',$event)"></AcornFormField></AcornInput>
     <AcornInput><AcornFormField label="RRF k"><input type="number" name="rrfK" min="1" step="1" :value="options.rrfK??''" @input="numeric('rrfK',$event)"></AcornFormField></AcornInput>
    </div>
    <AcornConfigurationForm :configuration="advanced" mode="edit" @configuration-change="settings" />
    <AcornInput v-if="options.surrounding"><AcornFormField label="Neighboring chunks to include"><input type="number" name="neighbors" min="1" max="10" step="1" :value="options.neighbors??''" @input="numeric('neighbors',$event)"></AcornFormField></AcornInput>
    <AcornText v-if="options.fieldWeighting" size="sm"><p>Field weighting is unavailable in this control and does not affect retrieval.</p></AcornText>
   </AcornStack></AcornDisclosure>
   <AcornText v-if="!available" size="sm"><p>Retrieval requires a connected SDK resource.</p></AcornText>
   <AcornButton variant="primary" size="sm"><button type="submit" :disabled="busy||!state.query.value.trim()||!available">Search</button></AcornButton>
  </AcornStack></form></AcornForm>
  <LoadingStatus v-if="busy" :message="`Searching for “${attemptedQuery}”…`" />
  <ReadFailureAlert v-else-if="state.error.value" :message="failureMessage" :hide-action="state.phase.value !== 'error' || !available" @retry="emit('retry')" />
  <section v-if="!busy&&state.response.value&&state.submitted.value" aria-label="Search results"><AcornStack>
   <AcornHeading size="sm"><h3>{{ partial?'Partial results': 'Results' }} for “{{ state.submitted.value.payload.query }}”</h3></AcornHeading>
   <AcornText size="sm"><p>{{ state.submitted.value.summary }}</p></AcornText>
   <AcornText v-if="state.previous.value" size="sm"><p>Previous results. The latest retrieval did not complete successfully.</p></AcornText>
   <AcornInlineAlert v-if="state.changed.value" tone="info" announcement="polite">
    <div data-acorn-inline-alert-message><AcornText size="sm"><p>Controls have changed since this retrieval.</p></AcornText></div>
   </AcornInlineAlert>
   <AcornInlineAlert v-if="state.indexChanged.value" tone="warning" announcement="polite">
    <div data-acorn-inline-alert-message><AcornText size="sm"><p>These results came from an earlier index. Search again to check the current index.</p></AcornText></div>
   </AcornInlineAlert>
   <AcornText size="sm"><p>{{ state.response.value.documents.length }} {{ state.response.value.documents.length===1?'result':'results' }}{{ partial?' (partial)':'' }}</p></AcornText>
   <AcornText v-if="metadata?.truncated" size="sm"><p>Results are truncated.</p></AcornText>
   <AcornText v-if="metadata?.threshold_applied_to==='none'" size="sm"><p>Threshold not applied.</p></AcornText>
   <AcornText v-else-if="metadata?.threshold_applied_to==='semantic_branch'" size="sm"><p>Threshold applied to the semantic branch.</p></AcornText>
   <AcornText v-else size="sm"><p>Threshold applied to all results.</p></AcornText>
   <AcornEmptyState v-if="!state.response.value.documents.length&&state.phase.value==='ready'" :value="{ heading: 'No results found.', headingLevel: 4 }" />
   <section v-for="group in state.response.value.documents.length?groups:[]" :key="group.name" :aria-label="group.name"><AcornStack>
    <AcornHeading size="sm"><h4>{{ group.name }}</h4></AcornHeading>
    <article v-for="row in group.rows" :key="row.id"><AcornStack>
     <AcornHeading size="sm"><h5>{{ row.title }}</h5></AcornHeading><div class="kb-search-badges"><AcornBadge v-if="row.source" size="sm">{{ row.source }}</AcornBadge><AcornBadge size="sm">{{ row.score }}</AcornBadge></div>
     <AcornText size="sm"><p>{{ row.content }}</p></AcornText><AcornText v-if="row.metrics.length" size="sm" tone="secondary"><p>{{ row.metrics.join(' · ') }}</p></AcornText>
    </AcornStack></article>
   </AcornStack></section>
  </AcornStack></section>
 </AcornStack></section>
</template>
<style scoped>.kb-search-controls{display:contents}.kb-search-numbers{display:flex;flex-wrap:wrap;gap:var(--acorn-space-md)}.kb-search-numbers>*{flex:1 1 180px;min-inline-size:0;max-inline-size:100%}.kb-search-badges{display:flex;flex-wrap:wrap;gap:var(--acorn-space-sm)}</style>

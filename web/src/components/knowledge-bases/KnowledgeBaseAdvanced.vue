<script setup lang="ts">
import{computed,ref,shallowRef,watch}from'vue';
import{AcornCheckbox,AcornConfigurationForm,AcornFormField,AcornInput,AcornStack}from'@esconsulting-io/acorn-ui-vue';
import type{ConfigurationFormConfiguration,ConfigurationChangeDetail}from'@esconsulting-io/acorn-ui-vue';
import{AcornText}from'../AcornTypography';
import{effectiveKnowledgeBaseOverlap,knowledgeBaseVectorFields}from'../../lib/knowledge-base-create';
import CreateFormDisclosure from '../CreateFormDisclosure.vue';
import type{KnowledgeBaseCreateDraft}from'../../lib/knowledge-base-create';
const props=defineProps<{draft:KnowledgeBaseCreateDraft;errors:Record<string,string>;validationAttempt:number}>();
const ingestionOpen=ref(false),enrichmentOpen=ref(false),multiVectorOpen=ref(false);
const ingestionInvalid=computed(()=>['chunkSize','chunkOverlap','chunkStrategy','vectorDatabase'].some(key=>props.errors[key]));
const enrichmentInvalid=computed(()=>Boolean(props.errors.enrichmentSchema||props.errors.metadata));
const multiVectorInvalid=computed(()=>Boolean(props.errors.multiVectorFields||Object.keys(props.errors).some(key=>key.startsWith('alpha:'))));
for(const [invalid,open] of [[ingestionInvalid,ingestionOpen],[enrichmentInvalid,enrichmentOpen],[multiVectorInvalid,multiVectorOpen]] as const){
 watch([invalid,()=>props.validationAttempt],([invalid])=>{if(invalid)open.value=true;},{immediate:true});
}
const emit=defineEmits<{draft:[draft:KnowledgeBaseCreateDraft]}>();
const ingestion=shallowRef<ConfigurationFormConfiguration>({fields:[
 {key:'chunkStrategy',kind:'select',label:'Chunking strategy',options:[{value:'default',label:'Server default'},...['Recursive','Markdown','HTML','Code','JSON'].map(label=>({value:label.toLowerCase(),label}))]},
 {key:'vectorDatabase',kind:'select',label:'Vector database',options:[{value:'pgvector',label:'pgvector'}]},
],values:{chunkStrategy:props.draft.chunkStrategy||'default',vectorDatabase:props.draft.vectorDatabase},defaults:{chunkStrategy:'default',vectorDatabase:'pgvector'}});
const enrichment=shallowRef<ConfigurationFormConfiguration>({fields:[{key:'autoLabels',kind:'boolean',label:'Auto labels'},
 {key:'enrichmentSchema',kind:'multiline',label:'Enrichment schema JSON'},
 {key:'metadata',kind:'multiline',label:'Knowledge base metadata JSON'},
],values:{autoLabels:props.draft.autoLabels,enrichmentSchema:props.draft.enrichmentSchema,metadata:props.draft.metadata},defaults:{autoLabels:false,enrichmentSchema:'',metadata:''}});
const vector=shallowRef<ConfigurationFormConfiguration>({fields:[{key:'multiVector',kind:'boolean',label:'Enable multi-vector'}],values:{multiVector:props.draft.multiVector},defaults:{multiVector:false}});
const jsonErrors=computed(()=>Object.fromEntries(['enrichmentSchema','metadata'].filter(key=>props.errors[key]).map(key=>[key,props.errors[key]!])));
const overlap=computed(()=>effectiveKnowledgeBaseOverlap(props.draft));
function values(detail:ConfigurationChangeDetail){const next={...props.draft};for(const[key,value]of Object.entries(detail.values)){if(key==='chunkStrategy'&&typeof value==='string')next.chunkStrategy=value==='default'?'':value;else if(key==='vectorDatabase'&&typeof value==='string')next.vectorDatabase=value;else if(key==='autoLabels'&&typeof value==='boolean')next.autoLabels=value;else if(key==='multiVector'&&typeof value==='boolean')next.multiVector=value;else if(key==='enrichmentSchema'&&typeof value==='string')next.enrichmentSchema=value;else if(key==='metadata'&&typeof value==='string')next.metadata=value;}emit('draft',next);}
function numeric(key:'chunkSize'|'chunkOverlap',event:Event){emit('draft',{...props.draft,[key]:(event.target as HTMLInputElement).value});}
function field(field:string,event:Event){const checked=(event.target as HTMLInputElement).checked;emit('draft',{...props.draft,multiVectorFields:checked?[...props.draft.multiVectorFields,field]:props.draft.multiVectorFields.filter(value=>value!==field)});}
function alpha(field:string,event:Event){const value=(event.target as HTMLInputElement).value,fieldAlphas={...props.draft.fieldAlphas};if(value==='')delete fieldAlphas[field];else fieldAlphas[field]=value;emit('draft',{...props.draft,fieldAlphas});}
</script>
<template>
 <AcornStack>
  <CreateFormDisclosure v-model:open="ingestionOpen" label="Ingestion" :summary="`${draft.chunkSize || 'Default'} characters · ${draft.vectorDatabase}`"><AcornStack>
   <div class="kb-advanced-numbers">
    <AcornInput><AcornFormField label="Chunk size (chars)" :error-message="errors.chunkSize??''"><input name="chunkSize" type="number" min="200" max="4000" step="any" :value="draft.chunkSize" @input="numeric('chunkSize',$event)"></AcornFormField></AcornInput>
    <AcornInput><AcornFormField label="Chunk overlap (chars)" :error-message="errors.chunkOverlap??''"><input name="chunkOverlap" type="number" min="0" :max="draft.chunkSize?Math.floor(Number(draft.chunkSize)/2):undefined" step="any" :value="draft.chunkOverlap" @input="numeric('chunkOverlap',$event)"></AcornFormField></AcornInput>
   </div>
   <AcornText v-if="overlap?.changed" size="sm"><p>Effective overlap: {{ new Intl.NumberFormat('en-US',{maximumFractionDigits:2}).format(overlap.percentage*100) }}% ({{ overlap.characters }} characters).</p></AcornText>
   <AcornConfigurationForm :configuration="ingestion" mode="edit" @configuration-change="values" />
  </AcornStack></CreateFormDisclosure>
  <CreateFormDisclosure v-model:open="enrichmentOpen" label="Enrichment" :summary="draft.autoLabels ? 'Auto labels on' : draft.enrichmentSchema || draft.metadata ? 'Custom enrichment' : 'No enrichment'"><AcornStack><AcornConfigurationForm :configuration="enrichment" mode="edit" :field-errors="jsonErrors" @configuration-change="values" /></AcornStack></CreateFormDisclosure>
  <CreateFormDisclosure v-model:open="multiVectorOpen" label="Multi-vector" :summary="draft.multiVector ? `${draft.multiVectorFields.length} fields enabled` : 'Disabled'"><AcornStack><AcornConfigurationForm :configuration="vector" mode="edit" @configuration-change="values" />
   <template v-if="draft.multiVector">
    <fieldset><legend>Multi-vector fields</legend><AcornStack direction="inline"><AcornCheckbox v-for="item in knowledgeBaseVectorFields" :key="item"><label><input type="checkbox" name="multiVectorFields" :checked="draft.multiVectorFields.includes(item)" @change="field(item,$event)">{{ item }}</label></AcornCheckbox></AcornStack></fieldset>
    <AcornText v-if="errors.multiVectorFields" size="sm" role="alert"><p>{{ errors.multiVectorFields }}</p></AcornText>
    <div class="kb-advanced-numbers"><AcornInput v-for="item in knowledgeBaseVectorFields" :key="item"><AcornFormField :label="`${item} alpha`" :error-message="errors[`alpha:${item}`]??''"><input :name="`alpha:${item}`" type="number" min="0" max="1" step="0.05" :value="draft.fieldAlphas[item]??''" @input="alpha(item,$event)"></AcornFormField></AcornInput></div>
   </template>
   <AcornText v-else-if="draft.multiVectorFields.length||Object.keys(draft.fieldAlphas).length" size="sm"><p>Multi-vector fields and weights are excluded while disabled.</p></AcornText>
  </AcornStack></CreateFormDisclosure>
 </AcornStack>
</template>
<style scoped>.kb-advanced-numbers{display:flex;flex-wrap:wrap;gap:var(--acorn-space-md)}.kb-advanced-numbers>*{flex:0 1 240px;max-inline-size:100%;min-inline-size:0}</style>

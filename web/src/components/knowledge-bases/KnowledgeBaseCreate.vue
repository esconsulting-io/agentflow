<script setup lang="ts">
import { computed,nextTick,ref,shallowRef,watch } from 'vue';
import { AcornSwitch,AcornButton,AcornConfigurationForm,AcornContentSection,AcornForm,AcornFormField,AcornInlineAlert,AcornLoadingIndicator,AcornInput,AcornRadio,AcornRadioGroup,AcornSelect,AcornStack,AcornTextArea } from '@es-agentflow/acorn-ui-vue';
import type { ConfigurationChangeDetail,ConfigurationFormConfiguration,FileUploadItem } from '@es-agentflow/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import CreateChoiceLabel from '../CreateChoiceLabel.vue';
import CreateDrawer from '../CreateDrawer.vue';
import CreateFormDisclosure from '../CreateFormDisclosure.vue';
import CreateFormSections from '../CreateFormSections.vue';
import DiscardChangesDialog from '../DiscardChangesDialog.vue';
import KnowledgeBaseFileSource from './KnowledgeBaseFileSource.vue';
import KnowledgeBaseWebsiteSource from './KnowledgeBaseWebsiteSource.vue';
import KnowledgeBaseAdvanced from './KnowledgeBaseAdvanced.vue';
import type { KnowledgeBaseCreateDraft } from '../../lib/knowledge-base-create';
import type { ModelAccessRepository } from '../../lib/model-access-repository';
import { deepEqual } from '../../lib/agents/draft';
import { applySuggestions, type SuggestSettings } from '../../lib/knowledge-base-suggestions';
import { defaultKnowledgeBaseDraft, mayContainPdf, normalizeKnowledgeBaseWebsiteUrl, validateKnowledgeBaseWebsite } from '../../lib/knowledge-base-create';
import { preferredVisionModel, type PdfVision } from '../../lib/pdf-vision';
import { modelOptionLabel } from '../../lib/model-display';
import { embeddingModels, savedEmbedding } from '../../lib/model-access-embedding';

const props=defineProps<{suggestSettings?:SuggestSettings|undefined;modelAccess:ModelAccessRepository|null;open:boolean;returnFocus:HTMLElement|null;draft:KnowledgeBaseCreateDraft;items:readonly FileUploadItem[];errors:Record<string,string>;error:string|null;busy:boolean;blocked:boolean;canCheck:boolean;checking:boolean;validationAttempt:number}>();
const emit=defineEmits<{draft:[draft:KnowledgeBaseCreateDraft];choose:[files:readonly File[]];remove:[id:string];submit:[];close:[];check:[]}>();
const form=ref<HTMLFormElement|null>(null);
const initialDraft=defaultKnowledgeBaseDraft();
const discardOpen=ref(false);
const discardReturn=shallowRef<HTMLElement|null>(null);
function requestClose(){
 if(props.busy||props.blocked){emit('close');return;}
 if(!props.items.length&&deepEqual(props.draft,{...initialDraft,source:props.draft.source})){emit('close');return;}
 discardReturn.value=document.activeElement instanceof HTMLElement?document.activeElement:null;
 discardOpen.value=true;
}
async function decideDiscard(discard:boolean){
 discardOpen.value=false;
 if(!discard)return;
 await nextTick();
 emit('close');
}
const sources=[
 {value:'files',label:'Upload files',description:'Use documents from your device.',icon:'action.upload'},
 {value:'website',label:'Website URL',description:'Follow links from a starting URL.',icon:'knowledge-base.source.website'},
] as const;
const appearanceKeys=['icon','iconColor'] as const;
const crawlKeys=['maxDepth','maxPages','crawlDelay','includePatterns','excludePatterns'];
const appearanceOpen=ref(false),advancedOpen=ref(false),crawlOpen=ref(false);
const detailsVisible=computed(()=>props.draft.source!=='files'||props.items.length>0);

const showVision=computed(()=>props.draft.source==='files'&&props.items.some(item=>mayContainPdf(item.file)));
const vision=shallowRef<PdfVision|null>(null);
const visionFailed=ref(false);
const visionRetry=ref(0);
const readImages=computed({
 get:()=>props.draft.imageTextModel!=='native-only',
 set:(on:boolean)=>emit('draft',{...props.draft,imageTextModel:on&&vision.value?preferredVisionModel(vision.value):'native-only'}),
});
watch(showVision,visible=>{if(!visible&&readImages.value)readImages.value=false;});
const missingVision=computed(()=>showVision.value&&readImages.value&&!vision.value?.choices.some(choice=>choice.id===props.draft.imageTextModel));
watch(()=>[props.open && showVision.value,props.modelAccess,visionRetry.value] as const,async ([active,repository],_,cleanup)=>{
 vision.value=null;
 visionFailed.value=false;
 if(!active||!repository?.readVision)return;
 const controller=new AbortController();
 cleanup(()=>controller.abort());
 try{
  const settings=await repository.readVision(controller.signal);
  if(!controller.signal.aborted)vision.value=settings;
 }catch{if(!controller.signal.aborted)visionFailed.value=true;}
},{immediate:true});
const embedding = shallowRef<{saved:string;choices:{id:string;name:string;provider:string}[]}|null>(null);
const loadingModels = ref(false), modelLoadFailed = ref(false);
const modelError = computed(()=>{
 if(modelLoadFailed.value)return 'Could not load embedding models. Reopen the form to try again.';
 if(!embedding.value)return '';
 const {saved,choices}=embedding.value;
 if(!choices.length)return 'No embedding models are available. Check provider access in Model Access.';
 return choices.some(m=>m.id===(props.draft.embeddingModel||saved))?'':'The selected embedding model is unavailable. Choose another model.';
});
const pending=shallowRef<AbortController|null>(null);
const suggestionState=ref<'ready'|'error'|'applied'>('ready');
const canSuggest=computed(()=>props.draft.source==='files'?props.items.length>0:!validateKnowledgeBaseWebsite(props.draft).websiteUrl);
watch([()=>props.open,()=>props.draft.source,()=>props.draft.websiteUrl,()=>props.items,()=>props.suggestSettings],(_,__,cleanup)=>{
 pending.value=null;
 suggestionState.value='ready';
 cleanup(()=>pending.value?.abort());
},{immediate:true,deep:false});
async function suggest(){
 if(!props.suggestSettings||pending.value||!canSuggest.value)return;
 const controller=new AbortController();
 pending.value=controller;
 suggestionState.value='ready';
 try{
  const source=props.draft.source==='files'?{files:props.items.map(item=>item.file)}:{url:normalizeKnowledgeBaseWebsiteUrl(props.draft.websiteUrl)};
  const result=await props.suggestSettings(source,controller.signal);
  if(controller.signal.aborted)return;
  emit('draft',applySuggestions(props.draft,result));
  suggestionState.value='applied';
 }catch{
  if(!controller.signal.aborted)suggestionState.value='error';
 }finally{
  if(!controller.signal.aborted)pending.value=null;
 }
}
const submitDisabled = computed(()=>Boolean(pending.value)||props.busy||props.blocked||loadingModels.value||missingVision.value||Boolean(modelError.value));

watch(()=>[props.open,props.modelAccess] as const,async ([open,repository],_,onCleanup)=>{
 embedding.value=null;

 modelLoadFailed.value=false;
 loadingModels.value=false;
 if(!open||!repository)return;
 const controller=new AbortController();
 const {signal}=controller;
 onCleanup(()=>controller.abort());
 loadingModels.value=true;
 try{
  const snapshot=repository.hostAndSnapshot?await repository.hostAndSnapshot(signal):{host:await repository.host(signal)};
  if(signal.aborted||snapshot.host.canManageTenant===false)return;
  if(snapshot.host.canManageTenant!==true||snapshot.readError)throw new Error('Model access unavailable');
  const [config,catalog]=snapshot.config&&snapshot.catalog?[snapshot.config,snapshot.catalog]:
   await Promise.all([repository.readConfigurations(signal),repository.readModelOptions(signal)]);
  if(signal.aborted)return;
  const saved=savedEmbedding(config);
  const choices=embeddingModels(config,catalog).filter(m=>m.available);
  embedding.value={saved,choices};
  if(!props.draft.embeddingModel&&choices[0]&&!choices.some(model=>model.id===saved)){
   initialDraft.embeddingModel=choices[0].id;
   emit('draft',{...props.draft,embeddingModel:choices[0].id});
  }
 }catch{
  if(!signal.aborted)modelLoadFailed.value=true;
 }finally{
  if(!signal.aborted)loadingModels.value=false;
 }
},{immediate:true});

const appearance=computed<ConfigurationFormConfiguration>(()=>({
 fields:[{key:'icon',label:'Icon',kind:'text'},{key:'iconColor',label:'Icon color',kind:'text'}],
 values:Object.fromEntries(appearanceKeys.map(key=>[key,props.draft[key]])),
 defaults:Object.fromEntries(appearanceKeys.map(key=>[key,initialDraft[key]])),
}));

function common(key:'name'|'description'|'group'|'tags'|'visibility'|'embeddingModel'|'imageTextModel',event:Event){
 const control=event.target as HTMLInputElement|HTMLTextAreaElement|HTMLSelectElement;
 const value=key==='embeddingModel'&&control.value===embedding.value?.saved?'':control.value;
 emit('draft',{...props.draft,[key]:value});
}
function appearanceChange(detail:ConfigurationChangeDetail){
 const draft={...props.draft};
 for(const key of appearanceKeys){const value=detail.values[key];if(typeof value==='string')draft[key]=value;}
 emit('draft',draft);
}
function selectSource(source:KnowledgeBaseCreateDraft['source']){
 if(!props.busy&&!props.blocked)emit('draft',{...props.draft,source});
}
let submitTimer:ReturnType<typeof setTimeout>|null=null;
function submit(){
 if(submitTimer!==null||!props.open||!detailsVisible.value||submitDisabled.value)return;
 submitTimer=setTimeout(()=>{
  submitTimer=null;
  if(props.open&&!submitDisabled.value)emit('submit');
 },0);
}
watch(()=>props.validationAttempt,async()=>{
 const key=Object.keys(props.errors).find(key=>Boolean(props.errors[key]));
 if(!key)return;
 if(props.draft.source==='website'&&crawlKeys.some(key=>props.errors[key]))crawlOpen.value=true;
 if(appearanceKeys.includes(key as typeof appearanceKeys[number]))appearanceOpen.value=true;
 else if(['chunkStrategy','vectorDatabase','chunkSize','chunkOverlap','autoLabels','enrichmentSchema','metadata','multiVector','multiVectorFields'].includes(key)||key.startsWith('alpha:'))advancedOpen.value=true;
 await nextTick();form.value?.querySelector<HTMLElement>(`[name="${key}"]`)?.focus();
});
</script>
<template>
 <CreateDrawer :open="open" title="Create Knowledge Base" heading-id="kb-create-heading" form-id="kb-create-form"
   submit-label="Create knowledge base" :submit-visible="detailsVisible" :submit-disabled="submitDisabled"
   close-aria-label="Close knowledge base creation" :initial-focus="null" :return-focus="returnFocus" @close="requestClose">
  <AcornStack><AcornForm layout="vertical" control-size="md"><form id="kb-create-form" ref="form" aria-labelledby="kb-create-heading" novalidate @submit.prevent="submit"><fieldset :inert="busy||blocked" :aria-disabled="busy||blocked?'true':undefined" class="kb-create-controls"><legend class="sr-only">Knowledge base creation</legend>
  <CreateFormSections>
   <AcornContentSection>
    <AcornHeading slot="heading" size="lg"><h3>Source</h3></AcornHeading>
    <AcornStack gap="--acorn-space-md">
     <AcornRadioGroup appearance="tiles" orientation="horizontal">
      <fieldset data-acorn-fieldset :disabled="busy||blocked">
       <legend class="sr-only">Source</legend>
       <div data-acorn-radio-options>
        <AcornRadio v-for="source in sources" :key="source.value">
         <label>
          <input type="radio" name="kb-source" :value="source.value" :checked="draft.source===source.value"
            :aria-labelledby="`kb-source-${source.value}-label`" :aria-describedby="`kb-source-${source.value}-help`"
            @change="selectSource(source.value)">
          <AppIcon :name="source.icon" data-acorn-radio-icon />
          <span>
           <CreateChoiceLabel :id="`kb-source-${source.value}-label`">{{ source.label }}</CreateChoiceLabel>
           <span :id="`kb-source-${source.value}-help`" data-radio-description>{{ source.description }}</span>
          </span>
         </label>
        </AcornRadio>
       </div>
      </fieldset>
     </AcornRadioGroup>
     <KnowledgeBaseFileSource v-if="draft.source==='files'" :items="items" :busy="busy||blocked" :error="errors.files??null"
       @choose="emit('choose',$event)" @remove="emit('remove',$event)" />
     <KnowledgeBaseWebsiteSource v-else :draft="draft" :errors="errors" v-model:settings-open="crawlOpen" @draft="emit('draft',$event)" />
    </AcornStack>
   </AcornContentSection>
   <div v-show="detailsVisible" class="kb-create-details" :aria-hidden="!detailsVisible">
    <AcornContentSection>
     <AcornHeading slot="heading" size="lg"><h3>Details</h3></AcornHeading>
     <AcornStack gap="--acorn-space-md">
      <template v-if="suggestSettings && canSuggest">
       <AcornButton v-if="suggestionState!=='applied'" variant="secondary" size="sm">
        <button type="button" :disabled="!!pending" @click="suggest">{{ pending ? 'Suggesting settings…' : 'Suggest settings with AI' }}</button>
       </AcornButton>
       <AcornInlineAlert v-if="suggestionState==='error'" tone="warning" announcement="polite">
        <div data-acorn-inline-alert-message>Couldn’t suggest settings. Check for readable text or enter details manually.</div>
       </AcornInlineAlert>
       <AcornText v-else size="sm" role="status"><p>{{ suggestionState==='applied' ? 'Review the suggested details and indexing settings before creating.' : 'Sends a text sample to your workspace model. AI usage applies.' }}</p></AcornText>
      </template>
      <AcornInput><AcornFormField label="Name" :error-message="errors.name??''">
       <input name="name" required :value="draft.name" @input="common('name',$event)">
      </AcornFormField></AcornInput>
      <AcornTextArea><AcornFormField label="Description" :error-message="errors.description??''">
       <textarea name="description" rows="2" :value="draft.description" @input="common('description',$event)"></textarea>
      </AcornFormField></AcornTextArea>
      <AcornLoadingIndicator v-if="loadingModels" aria-label="Loading embedding models" />
      <AcornFormField v-else-if="embedding?.choices.length" label="Embedding model" :error-message="modelError" help-text="This choice applies only to this knowledge base.">
       <AcornSelect :value="draft.embeddingModel||embedding.saved">
        <select name="embeddingModel" data-acorn-select-control @change="common('embeddingModel',$event)">
         <option v-if="modelError" disabled :value="draft.embeddingModel||embedding.saved">Choose an available model</option>
         <option v-for="model in embedding.choices" :key="model.id" :value="model.id">{{ modelOptionLabel(model) }}{{ model.id===embedding.saved?' · Default':'' }}</option>
        </select>
       </AcornSelect>
      </AcornFormField>
      <AcornInlineAlert v-else-if="modelError" tone="critical" announcement="assertive">
       <div data-acorn-inline-alert-message>{{ modelError }}</div>
      </AcornInlineAlert>
      <template v-if="showVision && (vision || readImages)">
       <AcornSwitch>
        <input id="kb-read-images" v-model="readImages" type="checkbox" role="switch" :disabled="!readImages && !vision?.choices.length" aria-labelledby="kb-read-title" aria-describedby="kb-read-help">
        <label for="kb-read-images">
         <span id="kb-read-title">Read images in PDFs</span>
         <span id="kb-read-help" data-switch-description>{{ vision?.choices.length ? 'Make text in images and scans searchable. Model usage may incur charges.' : 'Enable a vision model in Model Access to read images.' }}</span>
        </label>
       </AcornSwitch>
       <AcornFormField v-if="readImages && vision?.choices.length" label="PDF vision model" :error-message="missingVision ? 'Choose an available model or turn off image reading.' : ''" help-text="Changing this model affects only this knowledge base.">
        <AcornSelect :value="missingVision ? null : draft.imageTextModel">
         <select name="imageTextModel" data-acorn-select-control @change="common('imageTextModel',$event)">
          <option v-if="missingVision" disabled selected value="">Choose an available model</option>
          <option v-for="choice in vision.choices" :key="choice.id" :value="choice.id">{{ modelOptionLabel(choice) }}{{ choice.id===preferredVisionModel(vision)?' · Default':'' }}</option>
         </select>
        </AcornSelect>
       </AcornFormField>
      </template>
      <AcornInlineAlert v-else-if="visionFailed" tone="warning" announcement="polite">
       <div data-acorn-inline-alert-message>Could not load PDF vision models. Only document text will be indexed.</div>
       <div data-acorn-inline-alert-actions>
        <AcornButton variant="secondary" size="sm">
         <button type="button" @click="visionRetry++">Retry loading vision models</button>
        </AcornButton>
       </div>
      </AcornInlineAlert>
      <AcornInput><AcornFormField label="Group" :error-message="errors.group??''">
       <input name="group" :value="draft.group" @input="common('group',$event)">
      </AcornFormField></AcornInput>
      <AcornFormField label="Visibility" :error-message="errors.visibility??''"
        help-text="Private limits access to you and tenant admins. Public allows everyone in this workspace scope.">
       <AcornSelect :value="draft.visibility"><select name="visibility" data-acorn-select-control @change="common('visibility',$event)">
        <option value="private">Private</option>
        <option value="public">Public</option>
       </select></AcornSelect>
      </AcornFormField>
      <AcornInput><AcornFormField label="Tags" help-text="Separate tags with commas." :error-message="errors.tags??''">
       <input name="tags" :value="draft.tags" @input="common('tags',$event)">
      </AcornFormField></AcornInput>
     </AcornStack>
    </AcornContentSection>
    <AcornStack gap="--acorn-space-sm">
     <CreateFormDisclosure v-model:open="appearanceOpen" label="Appearance settings" :summary="`${draft.icon || 'No icon'} · ${draft.iconColor || 'Default color'}`">
      <AcornConfigurationForm :configuration="appearance" mode="edit" @configuration-change="appearanceChange" />
     </CreateFormDisclosure>
     <CreateFormDisclosure v-model:open="advancedOpen" label="Ingestion and indexing settings" :summary="`${draft.chunkSize || 'Default'} characters · ${draft.vectorDatabase || 'Default database'}`">
      <KnowledgeBaseAdvanced :draft="draft" :errors="errors" :validation-attempt="validationAttempt" @draft="emit('draft',$event)" />
     </CreateFormDisclosure>
    </AcornStack>
   </div>
  </CreateFormSections></fieldset></form></AcornForm>
  <AcornText v-if="busy" size="sm" role="status"><p>Submitting creation… You can close this drawer while it continues.</p></AcornText>
  <AcornInlineAlert v-if="error" tone="critical" announcement="assertive">
   <div data-acorn-inline-alert-message>
    <p v-if="canCheck">We couldn’t confirm creation. Your draft is still here.</p>
    <p>{{ error }}</p>
   </div>
   <div v-if="canCheck" data-acorn-inline-alert-actions>
    <AcornButton variant="secondary" size="sm">
     <button type="button" :disabled="checking" @click="emit('check')">{{ checking?'Checking…':'Check creation status' }}</button>
    </AcornButton>
   </div>
  </AcornInlineAlert></AcornStack>
 </CreateDrawer>
 <Teleport to="body">
  <DiscardChangesDialog :open="open && discardOpen" :return-focus="discardReturn"
   title="Discard knowledge base draft?" message="Your source selection and settings won’t be saved."
   @decide="decideDiscard" />
 </Teleport>
</template>
<style scoped>
.kb-create-controls{display:contents}
.kb-create-details{display:contents}
</style>

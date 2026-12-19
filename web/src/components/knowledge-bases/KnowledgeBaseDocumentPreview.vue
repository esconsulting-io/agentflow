<script setup lang="ts">
import DrawerRegion from "../DrawerRegion.vue";
import ReadFailureAlert from "../ReadFailureAlert.vue";
import {computed,nextTick,onBeforeUnmount,ref,watch} from 'vue';
import {AcornBadge,AcornButton,AcornCodeViewer,AcornFilePreview,AcornMarkdown,AcornPanel,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import type {FilePreviewState} from '@esconsulting-io/acorn-ui-vue';
import {AcornHeading} from '../AcornTypography';
import type {KnowledgeBaseDocumentPreviewState} from '../../lib/knowledge-base-document-preview';
import {knowledgeBaseDocumentSize} from '../../lib/knowledge-base-document-preview';
const props=defineProps<{preview:KnowledgeBaseDocumentPreviewState; compact: boolean}>();
const emit=defineEmits<{close:[];retry:[]}>();
const heading=ref<HTMLHeadingElement|null>(null),copied=ref(false),copying=ref(false);
let timer:ReturnType<typeof setTimeout>|null=null,attempt=0;
const document=computed(()=>props.preview.status==='ready'?props.preview.document:null);
const nativePreview=computed<FilePreviewState>(()=>{const file={id:props.preview.row.id,name:props.preview.row.name,key:props.preview.key};return props.preview.status==='loading'?{status:'loading',file}:document.value?.fallback?{status:'unsupported',file,message:document.value.fallback}:{status:'ready',kind:'content',file};});
const canCopy=computed(()=>document.value&&!document.value.fallback&&document.value.kind!=='markdown');
function reset(){attempt++;if(timer)clearTimeout(timer);timer=null;copied.value=false;copying.value=false;}
async function copy(){if(!canCopy.value||copying.value)return;const current=++attempt,key=props.preview.key,text=document.value!.text;copying.value=true;try{await navigator.clipboard.writeText(text);if(current!==attempt||key!==props.preview.key)return;copied.value=true;timer=setTimeout(()=>{if(current===attempt)copied.value=false;},1200);}catch{}finally{if(current===attempt)copying.value=false;}}
watch(()=>props.preview.key,async()=>{reset();await nextTick();const key=props.preview.key;
 requestAnimationFrame(()=>requestAnimationFrame(()=>{if(key===props.preview.key)heading.value?.focus({preventScroll:true});}));},{immediate:true});
onBeforeUnmount(reset);
</script>
<template>
 <AcornPanel label="Document preview" :dismiss-action="compact ? 'return' : 'close'"
   dismiss-label="Close document preview" @panel-dismiss-request="emit('close')">
  <AcornHeading slot="header" size="sm"><h2 ref="heading" tabindex="-1">Document preview</h2></AcornHeading>
  <DrawerRegion><AcornStack>
  <div v-if="document" class="kb-document-metadata"><AcornBadge size="sm">{{ document.source }}</AcornBadge><AcornBadge v-if="document.type" size="sm">{{ document.type }}</AcornBadge><AcornBadge size="sm">{{ knowledgeBaseDocumentSize(document.size) }}</AcornBadge></div>
  <ReadFailureAlert v-if="preview.status==='error'" :message="`Couldn’t preview ${preview.row.name}.`" @retry="emit('retry')" />
  <AcornFilePreview v-else :preview="nativePreview"><div data-acorn-file-preview-content>
   <AcornMarkdown v-if="document?.kind==='markdown'&&!document.fallback" :content="document.text" :heading-level="4" :code-wrap="true" />
   <AcornStack v-else-if="document&&!document.fallback"><AcornCodeViewer :content="document.text" :language="document.language" label="File contents" :wrap="true" :line-numbers="false" :show-copy="false" /><AcornButton variant="secondary" size="sm"><button type="button" :disabled="copying" @click="copy">{{ copied?'Copied':'Copy' }}</button></AcornButton></AcornStack>
  </div></AcornFilePreview>
 </AcornStack></DrawerRegion>
 </AcornPanel>
</template>
<style scoped>.kb-document-metadata{display:flex;flex-wrap:wrap;gap:var(--acorn-space-sm)}</style>

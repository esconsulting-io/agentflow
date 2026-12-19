<script lang="ts">
const pendingCatalogInstalls=new Map<string,Record<string,InstallState>>();
interface InstallState{pending:boolean;unconfirmed:boolean;unknown:boolean;result:import('../../lib/mcp-catalog').McpCatalogInstallResponse|null;error:string}
</script>
<script setup lang="ts">
import DrawerRegion from "../DrawerRegion.vue";
import type {McpCatalogInstallResponse} from '../../lib/mcp-catalog';

import {useReadRecovery} from "../../composables/useReadRecovery";
import {computed,nextTick,onBeforeUnmount,ref,shallowRef,watch} from 'vue';
import type {ComponentPublicInstance} from 'vue';
import {AcornTooltip,AcornBadge,AcornBox,AcornButton,AcornPanel,AcornInformationList,AcornLoadingIndicator,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import type { McpCatalogEntry as McpCatalogItem } from "../../lib/responses/mcp.ts";
import type {CatalogRow} from '../../lib/tools-catalog';
import type {ToolsOperationContext,ToolsRepository} from '../../lib/tools-repository';
import {ToolsOperationError} from '../../lib/tool-settings';
import {mcpInstallLabel,mcpProviderInstalled} from '../../lib/mcp-catalog';
import {mcpCredentialScopeLabel} from '../../lib/mcp-settings';
import {toolsResourceKey} from '../../lib/tools-workspace';
const props=defineProps<{repository:ToolsRepository;context:ToolsOperationContext;active:boolean;servers:readonly CatalogRow[];serversReady:boolean;refreshServers:()=>Promise<CatalogRow[]>;invalidateTools:()=>Promise<void>}>();
const emit=defineEmits<{busy:[value:boolean];close:[]}>();
const items=shallowRef<McpCatalogItem[]>([]),status=ref<'idle'|'loading'|'ready'|'error'|'unavailable'>('idle'),error=ref('');
const states=ref<Record<string,InstallState>>({}),headings=new Map<string,HTMLElement>(),heading=ref<HTMLHeadingElement|null>(null);
const catalogRead=useReadRecovery<McpCatalogItem[]>(()=>props.active);
const canList=computed(()=>props.context.host.mcpCatalog?.list!==false&&typeof props.repository.listMcpCatalog==='function');
const installAvailable=computed(()=>props.context.host.mcpCatalog?.install!==false&&typeof props.repository.installMcpCatalog==='function');
const key=(item:McpCatalogItem)=>item.catalog_id;
const stateFor=(item:McpCatalogItem)=>states.value[key(item)];
const installed=(item:McpCatalogItem)=>!stateFor(item)?.unconfirmed&&mcpProviderInstalled(item,props.servers);
function effectiveItem(item:McpCatalogItem){const result=stateFor(item)?.result;return result&&result.server===null?{...item,installable:false,next_action:result.next_action}:item;}
const label=(item:McpCatalogItem)=>mcpInstallLabel(effectiveItem(item),installed(item),installAvailable.value);
function disabled(item:McpCatalogItem){const state=stateFor(item);return status.value!=='ready'||!props.serversReady||!props.context.host.permissions.manage||!installAvailable.value||!effectiveItem(item).installable||installed(item)||Boolean(state?.pending||state?.unconfirmed);}
let listRequest:AbortController|null=null,generation=0,alive=true,statesHydrated=false,statesOwner=toolsResourceKey(props.context);const operations=new Map<string,AbortController>();
function reset(){catalogRead.cancel();if(statesHydrated){for(const state of Object.values(states.value))if(state.pending){state.pending=false;state.unknown=true;state.unconfirmed=true;state.error='The previous install outcome remains unknown. Check saved state.';}const retained=Object.fromEntries(Object.entries(states.value).filter(([,state])=>state.unconfirmed));if(Object.keys(retained).length)pendingCatalogInstalls.set(statesOwner,JSON.parse(JSON.stringify(retained)));else pendingCatalogInstalls.delete(statesOwner);}generation++;listRequest?.abort();listRequest=null;for(const request of operations.values())request.abort();operations.clear();items.value=[];statesOwner=toolsResourceKey(props.context);states.value=pendingCatalogInstalls.get(statesOwner)??{};statesHydrated=true;status.value='idle';error.value='';}
async function load(){
 if(!canList.value){status.value='unavailable';return;}listRequest?.abort();const request=listRequest=new AbortController(),version=generation,context=props.context;status.value='loading';error.value='';
 const repository=props.repository;
 try{
  await catalogRead.start(async signal=>{
   const result=await repository.listMcpCatalog(context,AbortSignal.any([signal,request.signal]));
   if(alive&&version===generation&&request===listRequest&&!request.signal.aborted&&!signal.aborted){
    items.value=result;status.value='ready';error.value='';
   }
   return result;
  });
 }
 catch(reason){if(alive&&version===generation&&request===listRequest&&!request.signal.aborted){status.value=reason instanceof ToolsOperationError&&reason.status===501?'unavailable':'error';error.value=reason instanceof Error?reason.message:'Unable to load MCP catalog.';}}
}
watch([()=>JSON.stringify([props.context.key,props.context.host.identity,props.context.host.state,props.context.host.permissions.manage,props.context.host.configurationScope,props.context.host.mcpCatalog]),()=>props.repository],()=>{reset();if(props.active)void load();},{immediate:true});
function retryCatalog(){
 if(catalogRead.failed.value)catalogRead.retry();
 else void load();
}
watch(()=>props.active,active=>{
 if(active&&status.value==='idle')void load();
 else if(active)catalogRead.wake();
 else if(status.value==='loading'){catalogRead.cancel();listRequest?.abort();listRequest=null;status.value='idle';}
});
function rememberHeading(id:string,element:Element|ComponentPublicInstance|null){if(element instanceof HTMLElement)headings.set(id,element);else headings.delete(id);}
async function readBack(item:McpCatalogItem,state:InstallState,context:ToolsOperationContext,request:AbortController,version:number){
 const results=await Promise.allSettled([props.repository.listMcpCatalog(context,request.signal),props.refreshServers(),props.invalidateTools()]);
 if(!alive||version!==generation||request.signal.aborted)return;
 const catalog=results[0],servers=results[1];if(catalog.status==='fulfilled')items.value=catalog.value;
 const failed=results.find(result=>result.status==='rejected');
 if(failed?.status==='rejected')throw new Error('Install accepted or outcome unknown, but refresh could not be verified. '+(failed.reason instanceof Error?failed.reason.message:'Readback failed.'));
 if(servers.status!=='fulfilled')throw new Error('Saved MCPs could not be verified.');
 const current=catalog.status==='fulfilled'?catalog.value.find(candidate=>candidate.catalog_id===item.catalog_id)??item:item;
 if(mcpProviderInstalled(current,servers.value)){state.unconfirmed=false;state.unknown=false;state.error='';return;}
 if(state.unknown){state.error='No installed provider was found. The install outcome remains unknown; refresh saved state again. Another install is unavailable until rejection is known.';return;}
 throw new Error('Install accepted, but this provider was not found in saved MCPs. Check the saved state again before retrying.');
}
async function install(item:McpCatalogItem){
 if(disabled(item)||props.context.host.state!=='ready')return;
 const input=structuredClone(item),identity=key(item),context=props.context,version=generation,request=new AbortController();operations.set(identity,request);
 states.value[identity]={pending:true,unconfirmed:false,unknown:false,result:null,error:''};const state=states.value[identity]!;
 try{state.result=await props.repository.installMcpCatalog(context,input.catalog_id,{default_credential_scope:input.default_credential_scope},request.signal);if(!alive||version!==generation||request.signal.aborted)return;if(state.result.server){state.unconfirmed=true;await readBack(input,state,context,request,version);}}
 catch(reason){if(!alive||version!==generation||request.signal.aborted)return;state.unknown=reason instanceof ToolsOperationError&&reason.status===202;state.unconfirmed=Boolean(state.result?.server)||state.unknown;state.error=reason instanceof Error?reason.message:'Unable to install MCP provider.';}
 finally{if(alive&&version===generation&&!request.signal.aborted){state.pending=false;operations.delete(identity);await focusAfter(item.catalog_id);}}
}
async function retry(item:McpCatalogItem){
 const state=stateFor(item);if(!state?.unconfirmed||state.pending||props.context.host.state!=='ready')return;
 const identity=key(item),context=props.context,version=generation,request=new AbortController();operations.set(identity,request);state.pending=true;state.error='';
 try{await readBack(item,state,context,request,version);}catch(reason){if(alive&&version===generation&&!request.signal.aborted)state.error=reason instanceof Error?reason.message:'MCP refresh could not be verified.';}
 finally{if(alive&&version===generation&&!request.signal.aborted){state.pending=false;operations.delete(identity);await focusAfter(item.catalog_id);}}
}
async function focusAfter(id:string){await nextTick();if(props.active&&document.activeElement===document.body)headings.get(id)?.focus({preventScroll:true});}
async function refreshSaved(){try{await props.refreshServers();}catch{}}
const pending=computed(()=>Object.values(states.value).some(state=>state.pending));
watch(pending,value=>emit('busy',value),{immediate:true,flush:'sync'});
function close(){if(!pending.value)emit('close');}
onBeforeUnmount(()=>{alive=false;reset();headings.clear();emit('busy',false);});
defineExpose({focusHeading:()=>heading.value?.focus({preventScroll:true})});
</script>
<template>
 <AcornPanel id="mcp-catalog-panel" label="MCP catalog" dismiss-action="close" dismiss-label="Close MCP catalog" @panel-dismiss-request="close">
  <AcornHeading slot="header" size="sm"><h2 id="mcp-catalog-heading" ref="heading" tabindex="-1">MCP Catalog</h2></AcornHeading>
  <section aria-labelledby="mcp-catalog-heading"><DrawerRegion><AcornStack>
   <AcornText v-if="status==='unavailable'" size="sm"><p>Hosted MCP catalog is unavailable in this workspace.</p></AcornText>
   <template v-else>
    <template v-if="status==='loading'"><AcornLoadingIndicator aria-hidden="true"/><AcornText size="sm" role="status"><p>Loading MCP catalog…</p></AcornText></template>
    <template v-if="status==='error'"><AcornText size="sm" role="alert"><p>{{error}}</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" :aria-disabled="catalogRead.unavailable.value || undefined" @click="retryCatalog">Retry MCP catalog</button></AcornButton></template>
    <AcornText v-if="status==='ready'&&!items.length" size="sm"><p>No MCP catalog entries available.</p></AcornText>
    <template v-if="items.length&&!serversReady"><AcornText size="sm"><p>Verify saved MCPs before installing another provider.</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="refreshSaved">Check saved MCPs</button></AcornButton></template>
    <div class="mcp-catalog-grid">
     <article v-for="item in items" :key="key(item)" :aria-labelledby="'mcp-provider-'+encodeURIComponent(item.catalog_id)"><AcornBox><AcornStack>
      <AcornHeading size="sm"><h3 :id="'mcp-provider-'+encodeURIComponent(item.catalog_id)" :ref="element=>rememberHeading(item.catalog_id,element)" tabindex="-1">{{item.display_name}}</h3></AcornHeading>
      <AcornText size="sm"><p>{{item.description}}</p></AcornText>
      <AcornInformationList><dl><div><dt>Default credential scope</dt><dd>{{mcpCredentialScopeLabel(item.auth_type,item.default_credential_scope)}}</dd></div></dl></AcornInformationList>
      <AcornText v-if="stateFor(item)?.result" size="sm" role="status"><p>{{stateFor(item)!.result!.message}}<template v-if="stateFor(item)!.result!.server&&stateFor(item)!.result!.provisioned_tool_names.length"> Provisioned {{stateFor(item)!.result!.provisioned_tool_names.length}} tools.</template></p></AcornText>
      <AcornBadge v-if="stateFor(item)?.unconfirmed" tone="warning" size="sm">Unconfirmed</AcornBadge>
      <AcornText v-if="stateFor(item)?.error" size="sm" role="alert"><p>{{stateFor(item)!.error}}</p></AcornText>
      <div class="tool-settings-actions"><AcornButton v-if="stateFor(item)?.unconfirmed" variant="secondary" size="sm" :loading="stateFor(item)?.pending"><button type="button" :disabled="stateFor(item)?.pending" @click="retry(item)">Check installation outcome</button></AcornButton><AcornTooltip><AcornButton :variant="!disabled(item)?'primary':'secondary'" size="sm" :loading="stateFor(item)?.pending"><button type="button" :disabled="Boolean((disabled(item)) && !(!context.host.permissions.manage ? 'Only an admin can install MCP providers.' : ''))" :aria-disabled="(disabled(item)) && (!context.host.permissions.manage ? 'Only an admin can install MCP providers.' : '') ? 'true' : undefined" @click="install(item)">{{label(item)}}</button></AcornButton><template #content><span>{{ (disabled(item)) ? (!context.host.permissions.manage ? 'Only an admin can install MCP providers.' : '') : '' }}</span></template></AcornTooltip></div>
     </AcornStack></AcornBox></article>
    </div>
   </template>
  </AcornStack></DrawerRegion></section>
 </AcornPanel>
</template>

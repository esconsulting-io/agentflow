import { retryRead } from '../lib/read-recovery.ts';
import {computed,onBeforeUnmount,ref,shallowRef,watch} from 'vue';
import type { Integration } from "../lib/responses/integrations.ts";
import type {ToolsOperationContext,ToolsRepository} from '../lib/tools-repository';
import type {CatalogRow} from '../lib/tools-catalog';
import type {IntegrationField} from '../lib/integration-settings';
import {oauthIdentity} from '../lib/mcp-oauth';
import {useIntegrationSettings} from './useIntegrationSettings';
export interface IntegrationReferencesView{records:Integration[];state:'idle'|'loading'|'ready'|'error'|'unavailable';error:string;selected:Integration|null;canCreate:boolean}
export function useIntegrationReferences(options:{context:()=>ToolsOperationContext|null;repository:()=>ToolsRepository;focus:(field:IntegrationField)=>void}){
 const records=shallowRef<Integration[]>([]),phase=ref<IntegrationReferencesView['state']>('idle'),error=ref(''),selectedId=ref<string|null>(null);
 let alive=true,request:AbortController|null=null,generation=0;
 const owner=computed(()=>{const context=options.context();return context?JSON.stringify([context.key,oauthIdentity(context)]):'';});
 const editor=useIntegrationSettings({context:options.context,repository:options.repository,refresh:()=>load(true),focus:options.focus,saved:record=>{selectedId.value=record.id;}});
 const view=computed<IntegrationReferencesView>(()=>({records:records.value,state:phase.value,error:error.value,selected:records.value.find(record=>record.id===selectedId.value)??null,canCreate:editor.canCreate.value&&phase.value==='ready'}));
 async function load(rethrow=false):Promise<CatalogRow[]>{
  request?.abort();const current=request=new AbortController(),context=options.context(),version=++generation,captured=owner.value;if(!context||context.host.state!=='ready'||context.host.integrations?.list===false){records.value=[];selectedId.value=null;phase.value='unavailable';if(rethrow)throw new Error('Saved integrations are unavailable.');return[];}phase.value='loading';error.value='';
  try{const rows=await retryRead(signal => options.repository().list('integrations',signal,{...context.host,contextKey:context.key}), current.signal);if(!alive||version!==generation||current.signal.aborted||owner.value!==captured)throw new Error('Integration reference context changed.');records.value=rows.flatMap(({integrationInfo})=>integrationInfo&&(integrationInfo.kind==='custom_api'||integrationInfo.source==='tenant')?[integrationInfo]:[]);if(!records.value.some(record=>record.id===selectedId.value))selectedId.value=null;phase.value='ready';return rows;}
  catch(reason){if(alive&&version===generation&&!current.signal.aborted&&owner.value===captured){phase.value='error';error.value='Saved integrations could not be read. Retry the reference list.';}if(rethrow)throw reason;return[];}
 }
 function select(id:string){if(phase.value==='ready'&&records.value.some(record=>record.id===id))selectedId.value=id;}
 function reset(){generation++;request?.abort();records.value=[];selectedId.value=null;phase.value='idle';error.value='';}
 watch(owner,reset);onBeforeUnmount(()=>{alive=false;reset();});
 return{view,editor,load,select,reset};
}

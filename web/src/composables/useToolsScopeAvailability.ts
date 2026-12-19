import {computed,onBeforeUnmount,ref,shallowRef,watch} from 'vue';
import type { EffectiveConfig } from "../lib/responses/resources/admin_scopes.ts";
import type {WorkspaceContext} from '../lib/workspace-scope';
import type {ToolsHost} from '../lib/tools-workspace';
import {toolsContextKey,toolsResourceKey} from '../lib/tools-workspace';
import type {ToolsRepository} from '../lib/tools-repository';
import {toolsScopeTarget} from '../lib/tools-scope';
import type {ToolsScopeResource,ToolsScopeTarget} from '../lib/tools-scope';
import {ToolsOperationError} from '../lib/tool-settings';
interface Operation{owner:string;target:ToolsScopeTarget;resource:ToolsScopeResource;enabled:boolean|null;accepted:boolean;unknown:boolean}
const journals=new Map<string,Operation>();
export function useToolsScopeAvailability(options:{host:()=>ToolsHost|null;context:()=>WorkspaceContext|undefined;repository:()=>ToolsRepository;denied:()=>Promise<void>}){
 const policy=shallowRef<EffectiveConfig|null>(null),resources=shallowRef<ToolsScopeResource[]>([]),state=ref<'loading'|'ready'|'error'>('loading'),error=ref(''),message=ref(''),busy=ref(false),operation=shallowRef<Operation|null>(null),confirm=shallowRef<{resource:ToolsScopeResource;enabled:boolean|null;source:HTMLElement}|null>(null),returnFocus=shallowRef<HTMLElement|null>(null);
 const target=computed(()=>{try{return toolsScopeTarget(options.context());}catch{return null;}}),contextKey=computed(()=>toolsContextKey(options.context()));
 const owner=computed(()=>{const host=options.host();return host?JSON.stringify([toolsResourceKey({key:contextKey.value,host}),target.value]):'';}),active=computed(()=>options.host()?.configurationScope==='override');
 const editable=computed(()=>active.value&&state.value==='ready'&&!busy.value&&!operation.value&&options.host()?.state==='ready'&&options.host()?.permissions.manage&&Boolean(target.value));
 let request:AbortController|null=null,version=0,alive=true;
 const current=(who:string,epoch:number,signal:AbortSignal)=>alive&&who===owner.value&&version===epoch&&!signal.aborted;
 function status(resource:ToolsScopeResource){const decision=policy.value?.resource_decisions.find(item=>item.resource_type===resource.type&&item.resource_id===resource.id),leaf=target.value;const local=Boolean(decision&&decision.scope_type===leaf?.scope_type&&decision.scope_id===leaf?.scope_id);const segment=options.context()?.path?.segments.find(item=>item.ref.scope_type===decision?.scope_type&&item.ref.scope_id===decision?.scope_id);return{enabled:decision?.enabled??resource.defaultEnabled,local,owner:decision?(local?'Local · ':'Inherited · ')+(segment?.display_name||segment?.label||decision.scope_id):'Tenant default'};}
 async function refresh(){
  if(!active.value)return;request?.abort();const signal=(request=new AbortController()).signal,epoch=++version,who=owner.value,host=options.host(),leaf=target.value;confirm.value=null;
  if(!host||host.state!=='ready'||!leaf){state.value='error';error.value='Choose an authorized leaf workspace before changing availability.';return;}
  state.value='loading';error.value='';const context={key:contextKey.value,host};
  try{const effectiveRead=options.repository().readEffectiveResources(context,leaf,signal).then(value=>({status:'fulfilled' as const,value}),reason=>({status:'rejected' as const,reason}));const lists=await Promise.allSettled((['tools','mcp-servers','integrations'] as const).map(section=>section==='integrations'&&host.integrations?.list===false?Promise.resolve([]):options.repository().list(section,signal,{...host,contextKey:contextKey.value})));if(!current(who,epoch,signal))return;
   const next:ToolsScopeResource[]=[];for(let index=0;index<lists.length;index++){const result=lists[index]!;if(result.status==='fulfilled'&&Array.isArray(result.value))for(const row of result.value)next.push({type:(['tool','mcp_server','integration'] as const)[index]!,id:row.id,name:row.name,defaultEnabled:index===0?row.enabled==='Enabled':index===1?row.status!=='Disabled':true});}if(next.length)resources.value=next;
   const effective=await effectiveRead;if(!current(who,epoch,signal))return;if(effective.status==='rejected')throw effective.reason;if(lists.some(result=>result.status==='rejected'))throw new Error('Resource references could not be read.');policy.value=effective.value as EffectiveConfig;
   const pending=operation.value??journals.get(who);if(pending){operation.value=pending;const local=policy.value.resource_bindings.find(item=>item.scope_type===leaf.scope_type&&item.scope_id===leaf.scope_id&&item.resource_type===pending.resource.type&&item.resource_id===pending.resource.id);const matches=pending.enabled===null?!local:local?.binding_document.enabled===pending.enabled&&status(pending.resource).enabled===pending.enabled;if(!matches)throw new Error('The availability outcome remains unconfirmed. Check saved policy; another mutation is unavailable.');journals.delete(who);operation.value=null;message.value='Availability verified from saved scope policy.';}
   state.value='ready';
  }catch(reason){if(!current(who,epoch,signal))return;state.value='error';error.value=(operation.value?.accepted?'Availability saved but unconfirmed. ':operation.value?'Availability outcome remains unknown. ':'')+(reason instanceof ToolsOperationError&&reason.status===403?'Scope policy access was denied.':reason instanceof Error?reason.message:'Effective policy could not be read.');if(reason instanceof ToolsOperationError&&reason.status===403)await options.denied();}
 }
 function change(resource:ToolsScopeResource,enabled:boolean|null,source:HTMLElement){if(!editable.value)return;returnFocus.value=source;if(resource.type==='integration')void write(resource,enabled);else confirm.value={resource,enabled,source};}
 async function write(resource:ToolsScopeResource,enabled:boolean|null){
  const leaf=target.value,host=options.host();if(!editable.value||!leaf||!host)return;confirm.value=null;busy.value=true;error.value='';message.value='';const who=owner.value,epoch=version,signal=(request=new AbortController()).signal,context={key:contextKey.value,host},pending:Operation={owner:who,target:leaf,resource:{...resource},enabled,accepted:false,unknown:false};operation.value=pending;journals.set(who,pending);
  try{if(enabled===null)await options.repository().deleteLeafBinding(context,leaf,resource.type,resource.id,signal);else await options.repository().saveLeafBinding(context,leaf,resource.type,resource.id,enabled,signal);pending.accepted=true;journals.set(who,pending);if(!current(who,epoch,signal))return;await refresh();}
  catch(reason){if(!current(who,epoch,signal))return;const unknown=reason instanceof ToolsOperationError&&reason.status===202;if(unknown){pending.unknown=true;journals.set(who,pending);state.value='error';error.value='Availability outcome remains unknown. Check saved policy before any other change.';}else{journals.delete(who);operation.value=null;error.value=reason instanceof Error?reason.message:'Availability change was rejected.';if(reason instanceof ToolsOperationError&&reason.status===403){state.value='error';await options.denied();}}}
  finally{if(alive&&owner.value===who)busy.value=false;}
 }
 function confirmChange(){const pending=confirm.value;if(pending)void write(pending.resource,pending.enabled);}
 watch([owner,active],()=>{version++;request?.abort();request=null;policy.value=null;resources.value=[];operation.value=journals.get(owner.value)??null;busy.value=false;confirm.value=null;error.value='';message.value='';if(active.value)void refresh();},{immediate:true});
 watch(()=>options.host()?.permissions.manage,allowed=>{if(!allowed)confirm.value=null;});
 onBeforeUnmount(()=>{alive=false;version++;request?.abort();confirm.value=null;});
 return{active,target,resources,policy,state,error,message,busy,operation,editable,confirm,returnFocus,status,refresh,change,confirmChange};
}

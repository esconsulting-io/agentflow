import { retryRead } from '../lib/read-recovery.ts';
import {computed,nextTick,onBeforeUnmount,reactive,ref,shallowRef,watch} from 'vue';
import type { McpCredential as McpCredentialResponse, McpDiscovery as McpDiscoveryResponse, McpServer } from "../lib/responses/mcp.ts";
import type {CatalogRow} from '../lib/tools-catalog';
import type {ToolsOperationContext,ToolsRepository} from '../lib/tools-repository';
import type {McpEditorView} from './useMcpSettings';
import {McpDiscoveryError,mcpCanTest,mcpStoredScope} from '../lib/mcp-discovery';
import {oauthIdentity} from '../lib/mcp-oauth';
import {toolsResourceKey} from '../lib/tools-workspace';

export interface McpSelfStatus{contextKey:string;identityKey:string;serverId:string;phase:'checking'|'ready'|'error';credential:McpCredentialResponse|null}
export interface McpDiscoveryView{
 key:string;serverId:string;catalog:McpDiscoveryResponse|null;loadState:'loading'|'ready'|'error';loadError:string;
 busy:'test'|'delete'|'refresh'|null;error:string;message:string;countsUnconfirmed:boolean;unknown:boolean;
 self:McpCredentialResponse|null;selfState:'checking'|'ready'|'error';reauthScope:'tenant'|'user'|null;
}
interface Journal{key:string;owner:string;serverId:string;name:string;kind:'test'|'delete';accepted:boolean;catalog?:McpDiscoveryResponse}
interface Options{
 editor:()=>McpEditorView|null;context:()=>ToolsOperationContext|null;repository:()=>ToolsRepository;
 refresh:()=>Promise<CatalogRow[]>;invalidateTools:()=>Promise<void>;notify:(message:string,error:boolean)=>void;
 busy:(editor:McpEditorView,value:'test'|'delete'|null)=>void;lock:(editor:McpEditorView,reason:string|null)=>void;
 clearSecrets:(editor:McpEditorView)=>void;removed:(editor:McpEditorView)=>Promise<void>;adopt:(editor:McpEditorView,server:McpServer)=>void;
}
const pendingOutcomes=new Map<string,Journal>(),removedIdentities=reactive(new Map<string,{owner:string;id:string}>());
const owner=(context:ToolsOperationContext)=>toolsResourceKey(context);
export function useMcpDiscovery(options:Options){
 const view=shallowRef<McpDiscoveryView|null>(null),confirmOpen=ref(false),confirmReturn=shallowRef<HTMLElement|null>(null),recovery=shallowRef<Journal|null>(null);
 let request:AbortController|null=null,generation=0,alive=true,active:{journal:Journal;editor:McpEditorView;request:AbortController}|null=null;
 const currentOwner=computed(()=>options.context()?owner(options.context()!):'');
 const hiddenIds=computed(()=>[...removedIdentities.values()].filter(item=>item.owner===currentOwner.value).map(item=>item.id));
 const selectedKey=computed(()=>{const editor=options.editor(),context=options.context();return editor?.mode==='manage'&&editor.server&&context?JSON.stringify([context.key,owner(context),editor.server.id,editor.identity,context.host.permissions.manage,context.host.state]):null;});
 const mutationKey=(context:ToolsOperationContext,id:string)=>JSON.stringify([owner(context),id]);
 const editable=computed(()=>{const context=options.context(),editor=options.editor();return Boolean(context?.host.state==='ready'&&context.host.permissions.manage&&context.host.configurationScope!=='override'&&editor&&!editor.readOnly&&!editor.externalLockReason&&!editor.busy&&!editor.journal&&!view.value?.unknown);});
 const canTest=computed(()=>Boolean(editable.value&&options.editor()?.server&&view.value&&view.value.loadState!=='loading'&&!(view.value.reauthScope==='user')&&mcpCanTest(options.editor()!.server!,view.value.self,view.value.selfState)));
 function isCurrent(target:McpDiscoveryView,version:number,signal:AbortSignal){return alive&&view.value===target&&generation===version&&!signal.aborted;}
 function interrupted(){if(active){pendingOutcomes.set(active.journal.key,{...active.journal});options.busy(active.editor,null);}request?.abort();request=null;active=null;generation++;confirmOpen.value=false;}
 async function select(){interrupted();view.value=null;const editor=options.editor(),context=options.context();recovery.value=[...pendingOutcomes.values()].find(item=>item.owner===currentOwner.value&&item.kind==='delete')??null;if(!editor?.server||editor.mode!=='manage'||!context)return;
  const key=mutationKey(context,editor.server.id),journal=pendingOutcomes.get(key),target=reactive({key,serverId:editor.server.id,catalog:journal?.catalog??null,loadState:'loading',loadError:'',busy:null,error:'',message:'',countsUnconfirmed:Boolean(journal?.accepted),unknown:Boolean(journal&&!journal.accepted),self:null,selfState:editor.server.auth_type==='oauth'?'checking':'ready',reauthScope:null}) as McpDiscoveryView;view.value=target;
  if(journal){options.lock(editor,'A previous MCP operation needs saved-state verification.');target.loadState='ready';target.error='A previous '+(journal.kind==='delete'?'removal':'connection test')+' is unconfirmed. Check saved state before another write.';return;}
  options.lock(editor,null);const operation=request=new AbortController(),version=generation;
  const serverId=editor.server.id;
  try{const saved=await retryRead(signal => options.repository().readMcpCatalog(context,serverId,signal), operation.signal);if(isCurrent(target,version,operation.signal)){target.catalog=saved;target.loadState='ready';}}
  catch{if(isCurrent(target,version,operation.signal)){target.loadState='error';target.loadError='The saved catalog could not be read. Retry saved tools.';}}
 }
 async function retrySaved(){
  const editor=options.editor(),context=options.context(),target=view.value;
  if(!editor?.server||!context||!target||target.loadState!=='error'||editor.busy||editor.journal||editor.externalLockReason)return;
  request?.abort();const operation=request=new AbortController(),version=++generation;target.loadState='loading';target.loadError='';
  const serverId=editor.server.id;
  try{const saved=await retryRead(signal => options.repository().readMcpCatalog(context,serverId,signal), operation.signal);if(isCurrent(target,version,operation.signal)){target.catalog=saved;target.loadState='ready';}}
  catch{if(isCurrent(target,version,operation.signal)){target.loadState='error';target.loadError='The saved catalog could not be read. Retry saved tools.';}}
 }
 watch(selectedKey,select,{immediate:true});
 function self(status:McpSelfStatus){const context=options.context(),target=view.value;if(!context||!target||status.contextKey!==context.key||status.identityKey!==oauthIdentity(context)||status.serverId!==target.serverId)return;target.self=status.credential;target.selfState=status.phase;}
 function invalidateSaved(){const target=view.value;if(!target)return;generation++;request?.abort();request=null;target.catalog=null;target.loadState='ready';target.message='';target.error='';target.countsUnconfirmed=false;target.reauthScope=null;}
 watch([()=>options.editor()?.identity,()=>options.editor()?.savedEpoch],([identity,epoch],[previousIdentity,previousEpoch])=>{if(identity===previousIdentity&&epoch!==previousEpoch)invalidateSaved();});
 async function readCollections(){const [servers,tools]=await Promise.allSettled([options.refresh(),options.invalidateTools()]);if(servers.status==='rejected'||tools.status==='rejected')throw new Error('Saved collections could not be refreshed.');return servers.value;}
 async function refreshAfterTest(target:McpDiscoveryView,editor:McpEditorView,version:number,signal:AbortSignal){const rows=await readCollections();if(!isCurrent(target,version,signal))return;const saved=rows.find(row=>row.id===target.serverId)?.mcpInfo;if(!saved)throw new Error('The saved MCP server was not returned.');options.adopt(editor,saved);target.countsUnconfirmed=false;pendingOutcomes.delete(target.key);options.lock(editor,null);target.message='Connection succeeded.';}
 async function test(){const editor=options.editor(),context=options.context(),target=view.value;if(!editor?.server||!context||!target||!canTest.value)return;const operation=request=new AbortController(),version=generation,journal:Journal={key:target.key,owner:owner(context),serverId:editor.server.id,name:editor.server.display_name,kind:'test',accepted:false};active={journal,editor,request:operation};target.busy='test';target.error='';target.message='';options.busy(editor,'test');
  try{const result=await options.repository().testMcpServer(context,editor.server.id,mcpStoredScope(editor.server),operation.signal);journal.accepted=true;journal.catalog=result;pendingOutcomes.set(journal.key,{...journal});if(!isCurrent(target,version,operation.signal))return;target.catalog=result;target.loadState='ready';target.reauthScope=null;target.countsUnconfirmed=true;try{await refreshAfterTest(target,editor,version,operation.signal);}catch{if(isCurrent(target,version,operation.signal)){target.message='Connection succeeded, but server counts or the Tools catalog are unconfirmed. Check saved state to verify them.';options.lock(editor,'Saved collections need verification.');}}}
  catch(reason){if(!isCurrent(target,version,operation.signal))return;target.catalog=null;target.loadState='ready';target.countsUnconfirmed=false;if(reason instanceof McpDiscoveryError&&reason.status===202){target.unknown=true;pendingOutcomes.set(journal.key,{...journal});options.lock(editor,'The connection test outcome is unknown.');target.error='The connection test outcome is unknown. A saved catalog cannot prove this test succeeded. Check saved state before another write.';}else{pendingOutcomes.delete(journal.key);options.lock(editor,null);const reauth=reason instanceof McpDiscoveryError?reason.reauth:null;if(reauth){target.reauthScope=reauth.credential_scope??mcpStoredScope(editor.server);target.error=reauth.message||'Saved credentials need re-authorization.';}else target.error='The connection test failed. You can retry Test connection.';}}
  finally{if(isCurrent(target,version,operation.signal)){target.busy=null;options.busy(editor,null);}if(active?.request===operation)active=null;}
 }
 function requestRemove(source:HTMLElement){if(!editable.value)return;confirmReturn.value=source;confirmOpen.value=true;}
 function cancelRemove(){confirmOpen.value=false;}
 async function verifyRemoval(journal:Journal,editor:McpEditorView|null,version:number,signal:AbortSignal){
  const results=await Promise.allSettled([options.refresh(),options.invalidateTools()]);if(!alive||version!==generation||signal.aborted)return;
  const servers=results[0];if(servers.status==='rejected'||results[1].status==='rejected')throw new Error('The collections could not be refreshed.');
  if(servers.value.some(row=>row.id===journal.serverId))throw new Error('The removed server is still present in the returned list.');
  removedIdentities.set(journal.key,{owner:journal.owner,id:journal.serverId});pendingOutcomes.delete(journal.key);recovery.value=null;if(editor)await options.removed(editor);if(alive&&journal.owner===currentOwner.value)options.notify(journal.name+' removed.',false);
 }
 async function confirmRemove(){const editor=options.editor(),context=options.context(),target=view.value;if(!confirmOpen.value||!editable.value||!editor?.server||!context||!target)return;confirmOpen.value=false;const operation=request=new AbortController(),version=generation,journal:Journal={key:target.key,owner:owner(context),serverId:editor.server.id,name:editor.server.display_name,kind:'delete',accepted:false};active={journal,editor,request:operation};target.busy='delete';target.error='';options.busy(editor,'delete');await nextTick();
  try{await options.repository().deleteMcpServer(context,editor.server.id,operation.signal);journal.accepted=true;pendingOutcomes.set(journal.key,{...journal});removedIdentities.set(journal.key,{owner:journal.owner,id:journal.serverId});if(!isCurrent(target,version,operation.signal))return;recovery.value={...journal};await options.removed(editor);const removalVersion=generation;const refreshRequest=request=new AbortController();try{await verifyRemoval(journal,null,removalVersion,refreshRequest.signal);}catch{if(alive&&generation===removalVersion){recovery.value={...journal};options.notify(journal.name+' removed, but collection refresh is unconfirmed. Use Check saved state to verify the list.',true);}}}
  catch(reason){if(!isCurrent(target,version,operation.signal))return;if(reason instanceof McpDiscoveryError&&reason.status===202){pendingOutcomes.set(journal.key,{...journal});target.unknown=true;recovery.value={...journal};options.clearSecrets(editor);options.lock(editor,'The removal outcome is unknown.');target.error='The removal outcome is unknown. Check saved state before another write.';}else{pendingOutcomes.delete(journal.key);options.lock(editor,null);target.error='The server could not be removed. You can retry Remove server.';}}
  finally{if(isCurrent(target,version,operation.signal)){target.busy=null;options.busy(editor,null);}if(active?.request===operation)active=null;}
 }
 const refreshing=ref(false);
 async function refresh(){if(refreshing.value||options.editor()?.busy)return;refreshing.value=true;const operation=request=new AbortController(),version=generation,editor=options.editor(),target=view.value,journal=target?pendingOutcomes.get(target.key):recovery.value;if(target)target.busy='refresh';
  try{if(journal?.kind==='delete'){await verifyRemoval(journal,editor,version,operation.signal);return;}const rows=journal?.kind==='test'?await readCollections():await options.refresh();if(!alive||version!==generation||operation.signal.aborted)return;if(target&&editor){const saved=rows.find(row=>row.id===target.serverId)?.mcpInfo;if(!saved)throw new Error('The selected server was not returned.');options.adopt(editor,saved);if(journal?.kind==='test'&&!journal.accepted){target.error='The connection test outcome is still unknown. Saved server counts do not prove its result.';return;}if(journal?.kind==='test'){pendingOutcomes.delete(journal.key);target.countsUnconfirmed=false;options.lock(editor,null);target.message='Connection succeeded.';target.error='';}}}
  catch{if(alive&&version===generation){if(journal?.kind==='delete'){recovery.value={...journal};options.notify(journal.accepted?journal.name+' removed, but collection refresh is unconfirmed. Use Check saved state to verify the list.':'Removal is still unconfirmed. Check saved state before another write.',true);}else if(target)target.error='Saved server counts or the Tools catalog could not be refreshed.';}}
  finally{refreshing.value=false;if(target&&view.value===target)target.busy=null;}
 }
 onBeforeUnmount(()=>{interrupted();alive=false;});
 return{view,canTest,editable,hiddenIds,recovery,refreshing,confirmOpen,confirmReturn,self,test,retrySaved,requestRemove,cancelRemove,confirmRemove,refresh};
}

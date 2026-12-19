import {computed,nextTick,onBeforeUnmount,reactive,ref,shallowRef,watch} from 'vue';
import type { McpCredential as McpCredentialResponse, McpServer } from "../lib/responses/mcp.ts";
import type { McpServerUpdateRequest as McpServerUpdateOptions } from '@es-agentflow/sdk';
import {settleToolsFocus,toolsActiveElement,toolsLeaveReturnTarget} from '../lib/tools-focus';
import type {PrepareToolsCloseFocus} from '../lib/tools-focus';
import type {CatalogRow} from '../lib/tools-catalog';
import type {ToolsOperationContext,ToolsRepository} from '../lib/tools-repository';
import {toolsResourceKey,type ToolsHost} from '../lib/tools-workspace';
import {emptyMcpSettings,mcpCreatePayload,mcpCredentialPayload,mcpServerSlug,mcpSettingsFromServer,mcpUpdatePayload,newMcpHeader,McpSettingsError} from '../lib/mcp-settings';
import type {McpHeaderRow,McpSettingsDraft,McpSettingsField} from '../lib/mcp-settings';
import {ToolsOperationError} from '../lib/tool-settings';
interface McpJournal{kind:'create'|'server'|'credential';serverId:string|null;name:string;accepted:boolean;uncertain:boolean;patch?:McpServerUpdateOptions;credentialAck?:McpCredentialResponse;createComplete?:boolean}
export interface McpEditorView{identity:number;contextKey:string;realm:string;mode:'create'|'manage';server:McpServer|null;draft:McpSettingsDraft;baseline:string;headers:McpHeaderRow[];busy:'create'|'server'|'credentials'|'refresh'|'oauth'|'test'|'delete'|null;error:string;field:McpSettingsField;message:string;readOnly:boolean;savedEpoch:number;externalLockReason:string|null;journal:McpJournal|null;source:HTMLButtonElement;fallback:HTMLElement|null}
interface Options{host:()=>ToolsHost|null;key:()=>string;repository:()=>ToolsRepository;refresh:()=>Promise<CatalogRow[]>;created?:(server:McpServer)=>void;prepareCloseFocus:PrepareToolsCloseFocus}
const settingsKey=(draft:McpSettingsDraft)=>JSON.stringify(draft);
const pendingMcpOperations=new Map<string,McpJournal>();
function clearHeaders(view:McpEditorView){for(const row of view.headers){row.name='';row.value='';}view.headers=[newMcpHeader()];}
export function useMcpSettings(options:Options){
 const view=shallowRef<McpEditorView|null>(null),leaveOpen=ref(false),leaveReturn=shallowRef<HTMLElement|null>(null);const journals=pendingMcpOperations;
 let request:AbortController|null=null,generation=0,epoch=0,leaveResolve:((accepted:boolean)=>void)|null=null,alive=true;
 const editable=computed(()=>Boolean(options.host()?.state==='ready'&&options.host()?.permissions.manage&&options.host()?.configurationScope!=='override'&&!view.value?.readOnly&&!view.value?.externalLockReason));
 const dirty=computed(()=>Boolean(view.value&&(settingsKey(view.value.draft)!==view.value.baseline||view.value.headers.some(row=>row.name||row.value))));
 function clear(){const target=view.value;if(!target?.server||target.busy||target.journal||!editable.value)return;target.draft=mcpSettingsFromServer(target.server);target.baseline=settingsKey(target.draft);clearHeaders(target);target.error='';target.field=null;target.message='';}
 async function save(){
  const target=view.value;if(!target?.server||target.busy||target.journal||!editable.value||!dirty.value)return;
  const metadataDirty=settingsKey(target.draft)!==target.baseline,credentialsDirty=target.headers.some(row=>row.name||row.value);
  target.error='';target.field=null;target.message='';
  try{if(metadataDirty)mcpUpdatePayload(target.server,target.draft);if(credentialsDirty){const credential=mcpCredentialPayload(target.headers);credential.payload={};}}catch(reason){fail(target,reason);return;}
  if(metadataDirty)await saveServer();
  if(view.value!==target||target.busy||target.journal||target.error)return;
  if(credentialsDirty)await saveCredentials();
 }
 const journalKey=(serverId:string|null,name:string,context=options.host()?toolsResourceKey({key:options.key(),host:options.host()!}):options.key())=>JSON.stringify([context,serverId??name]);
 const current=(candidate:McpEditorView,version:number,signal:AbortSignal)=>alive&&view.value===candidate&&generation===version&&!signal.aborted;
 function snapshot():ToolsOperationContext{const host=options.host();if(!host||!editable.value)throw new McpSettingsError('Only an admin can change MCP settings.',403);return{key:options.key(),host};}
 function invalidate(){generation++;if(view.value){if(view.value.busy&&view.value.journal){view.value.journal.uncertain=true;journals.set(journalKey(view.value.journal.serverId,view.value.journal.name,view.value.realm),{...view.value.journal});}clearHeaders(view.value);}request?.abort();request=null;view.value=null;leaveOpen.value=false;leaveResolve?.(false);leaveResolve=null;}
 watch(()=>JSON.stringify([options.key(),options.host()?.identity]),invalidate);
 watch(()=>options.host(),(host,previous)=>{if(!view.value)return;if(!host||host.state!=='ready'){invalidate();return;}if(previous?.permissions.manage&&!host.permissions.manage){if(view.value.busy&&view.value.journal){view.value.journal.uncertain=true;journals.set(journalKey(view.value.journal.serverId,view.value.journal.name,view.value.realm),{...view.value.journal});}request?.abort();request=null;generation++;clearHeaders(view.value);view.value.busy=null;view.value.readOnly=true;if(view.value.server){view.value.draft=mcpSettingsFromServer(view.value.server);view.value.baseline=settingsKey(view.value.draft);}view.value.error='MCP settings are read-only in this workspace.';}});
 function open(server:McpServer|null,source:HTMLButtonElement,fallback:HTMLElement|null){
  if(!options.host()||options.host()?.state!=='ready'||!server&&(options.host()?.configurationScope==='override'||!editable.value))return false;
  if(view.value?.busy||view.value&&dirty.value)return false;
  const draft=server?mcpSettingsFromServer(server):emptyMcpSettings(),existing=server?journals.get(journalKey(server.id,server.name))??journals.get(journalKey(null,server.name)):undefined;
  view.value=reactive({identity:++epoch,contextKey:options.key(),realm:toolsResourceKey({key:options.key(),host:options.host()!}),mode:server?'manage':'create',server:server?structuredClone(server):null,draft,baseline:settingsKey(draft),headers:[newMcpHeader()],busy:null,error:existing?'A previous MCP write needs saved-state verification.':'',field:null,message:'',readOnly:false,savedEpoch:0,externalLockReason:null,journal:existing?{...existing}:null,source,fallback}) as McpEditorView;return true;
 }
 function change(values:Record<string,string|boolean>){const target=view.value;if(!target||target.busy||target.journal||!editable.value)return;for(const [key,value]of Object.entries(values)){if(key==='enabled')target.draft.status=value?'active':'disabled';else if(key==='auth'&&target.mode==='create'){target.draft.auth=value as McpSettingsDraft['auth'];target.draft.defaultScope=value==='oauth'?'user':'tenant';target.draft.allowedScopes=[target.draft.defaultScope];}else if(['displayName','description','icon','endpointUrl'].includes(key))Object.assign(target.draft,{[key]:value});}if(target.mode==='create'){target.draft.name=mcpServerSlug(target.draft.displayName);const prior=journals.get(journalKey(null,target.draft.name,target.realm));if(prior){target.journal={...prior};target.error='A previous server creation needs saved-state verification.';return;}}target.field=null;target.error='';target.message='';}
 function changeHeader(index:number,field:'name'|'value',value:string){const target=view.value;if(!target||target.busy||target.journal||!editable.value||!target.headers[index])return;target.headers[index]![field]=value;target.error='';target.message='';}
 function addHeader(){if(view.value&&!view.value.busy&&!view.value.journal&&editable.value)view.value.headers.push(newMcpHeader());}
 function removeHeader(index:number){if(!view.value||view.value.busy||view.value.journal||!editable.value)return;view.value.headers.splice(index,1);if(!view.value.headers.length)view.value.headers.push(newMcpHeader());}
  function decide(discard:boolean){const target=leaveReturn.value,editor=view.value;if(discard&&editor)leaveReturn.value=editor.source.isConnected?editor.source:editor.fallback;leaveOpen.value=false;leaveResolve?.(discard);leaveResolve=null;if(!discard)void nextTick().then(()=>settleToolsFocus(target,true,()=>editor!==null&&!leaveOpen.value&&view.value===editor&&options.key()===editor.contextKey));}
 function returnTarget(target: McpEditorView) {
  if (target.source.isConnected && target.source.getClientRects().length) return target.source;
  const row = target.server ? document.getElementById('mcp-manage-' + target.server.id) : null;
  return row?.getClientRects().length ? row : target.fallback;
 }
 async function close(origin?: HTMLElement, explicit = false) {
  const target = view.value;
  if (!target) return true;
  if (target.busy) return false;
  const active = origin ?? toolsActiveElement();
  const recover = explicit || !active || active === document.body || Boolean(document.getElementById('mcp-server-panel')?.contains(active));
  if (dirty.value) {
   if (leaveResolve) return false;
   leaveReturn.value = toolsLeaveReturnTarget(active);
   leaveOpen.value = true;
   const accepted = await new Promise<boolean>(resolve => leaveResolve = resolve);
   if (!accepted || view.value !== target) return false;
  }
  clearHeaders(target);
  const restoreFocus = options.prepareCloseFocus(() => returnTarget(target), () => !view.value && options.key() === target.contextKey, recover ? null : active);
  view.value = null;
  await nextTick();
  await restoreFocus?.();
  return true;
 }
 function fail(target:McpEditorView,reason:unknown){target.error=reason instanceof Error?reason.message:'MCP settings could not be saved.';target.field=reason instanceof McpSettingsError?reason.field:null;if(reason instanceof ToolsOperationError&&reason.status===403)target.readOnly=true;}
 function withCredential(server:McpServer,credential:McpCredentialResponse):McpServer{return{...server,credentials:[...server.credentials.filter(item=>item.credential_scope!==credential.credential_scope),{credential_scope:credential.credential_scope,user_id:credential.user_id,auth_type:credential.auth_type,status:credential.status,background_safe:credential.background_safe,refreshable:credential.refreshable}]};}
 async function readBack(target:McpEditorView,version:number,signal:AbortSignal){
  const journal=target.journal;if(!journal)return;const rows=await options.refresh();if(!current(target,version,signal))return;const saved=rows.find(row=>journal.serverId?row.id===journal.serverId:row.mcpInfo?.name===journal.name)?.mcpInfo;
  if(!saved)throw new Error('Saved MCP server could not be verified. Check saved state again before another write.');
  if(journal.kind==='credential'&&!journal.credentialAck){target.server=structuredClone(saved);throw new Error('Credential outcome is still unknown. Saved summary alone does not verify this replacement.');}
  if(journal.patch&&Object.entries(journal.patch).some(([key,value])=>JSON.stringify(saved[key])!==JSON.stringify(value)))throw new Error('Saved MCP settings do not yet match this operation. Check saved state again before another write.');
  if(journal.credentialAck&&!saved.credentials.some(item=>item.credential_scope===journal.credentialAck!.credential_scope&&item.auth_type===journal.credentialAck!.auth_type&&item.status===journal.credentialAck!.status))throw new Error('Saved credential summary could not be verified. Check saved state again before another write.');
  journals.delete(journalKey(journal.serverId,journal.name,target.realm));journals.delete(journalKey(null,journal.name,target.realm));target.server=structuredClone(saved);if(journal.kind!=='credential'||journal.createComplete){target.draft=mcpSettingsFromServer(saved);target.baseline=settingsKey(target.draft);}target.error='';target.field=null;target.journal=null;
  if(journal.createComplete){target.message='Server added.';options.created?.(saved);clearHeaders(target);target.busy=null;await close();return;}
  if(target.mode==='create')target.identity=++epoch;target.mode='manage';target.message=journal.kind==='credential'?'Credentials saved.':'Server saved.';
 }
 async function create(){const target=view.value;if(!target||target.mode!=='create'||target.busy||target.journal||!editable.value)return;let serverPayload,credentialPayload;try{serverPayload=mcpCreatePayload(target.draft);credentialPayload=target.draft.auth==='static_headers'?mcpCredentialPayload(target.headers):null;}catch(reason){fail(target,reason);return;}
  const context=snapshot(),version=generation,operation=request=new AbortController();target.busy='create';target.error='';target.message='';target.journal={kind:'create',serverId:null,name:serverPayload.name,accepted:false,uncertain:false};
  try{const saved=await options.repository().createMcpServer(context,serverPayload,operation.signal);target.journal.accepted=true;target.journal.serverId=saved.id;if(!current(target,version,operation.signal))return;target.server=saved;
   if(credentialPayload){target.journal.kind='credential';try{const ack=await options.repository().upsertMcpCredential(context,saved.id,credentialPayload,operation.signal);target.journal.credentialAck=ack;if(!current(target,version,operation.signal)){journals.set(journalKey(saved.id,saved.name,target.realm),{...target.journal});return;}target.server=withCredential(saved,ack);clearHeaders(target);}catch(reason){if(!current(target,version,operation.signal))return;clearHeaders(target);target.mode='manage';target.identity=++epoch;target.draft=mcpSettingsFromServer(saved);target.baseline=settingsKey(target.draft);if(reason instanceof ToolsOperationError&&reason.status===202){target.journal={kind:'credential',serverId:saved.id,name:saved.name,accepted:false,uncertain:true};journals.set(journalKey(saved.id,saved.name,target.realm),{...target.journal});target.error='Server was added, but credential setup is unconfirmed. '+reason.message;return;}target.journal=null;target.error='Server was added, but credential setup failed. Save credentials here. '+(reason instanceof Error?reason.message:'Request rejected.');try{await options.refresh();}catch{target.error+=' The server list could not be refreshed.';}return;}}
   target.journal.createComplete=true;clearHeaders(target);journals.set(journalKey(saved.id,saved.name,target.realm),{...target.journal});try{await readBack(target,version,operation.signal);}catch(reason){if(current(target,version,operation.signal))target.error='Server saved but unconfirmed after refresh. '+(reason instanceof Error?reason.message:'Readback failed.');}
  }catch(reason){if(!current(target,version,operation.signal))return;if(reason instanceof ToolsOperationError&&reason.status===202){target.journal!.uncertain=true;clearHeaders(target);journals.set(journalKey(target.journal!.serverId,target.journal!.name,target.realm),{...target.journal!});fail(target,reason);}else{target.journal=null;fail(target,reason);}}
  finally{if(credentialPayload?.payload?.headers)for(const key of Object.keys(credentialPayload.payload.headers as Record<string,string>))delete(credentialPayload.payload.headers as Record<string,string>)[key];if(current(target,version,operation.signal))target.busy=null;}
 }
 async function saveServer(){const target=view.value;if(!target?.server||target.busy||target.journal||!editable.value)return;let patch;try{patch=mcpUpdatePayload(target.server,target.draft);}catch(reason){fail(target,reason);return;}const context=snapshot(),version=generation,operation=request=new AbortController();target.busy='server';target.error='';target.message='';target.journal={kind:'server',serverId:target.server.id,name:target.server.name,accepted:false,uncertain:false,patch};
  try{const saved=await options.repository().updateMcpServer(context,target.server.id,patch,operation.signal);target.journal.accepted=true;if(!current(target,version,operation.signal))return;target.server=saved;target.savedEpoch++;target.baseline=settingsKey(target.draft);journals.set(journalKey(saved.id,saved.name,target.realm),{...target.journal});try{await readBack(target,version,operation.signal);}catch(reason){if(current(target,version,operation.signal))target.error='Server saved but unconfirmed after refresh. '+(reason instanceof Error?reason.message:'Readback failed.');}}
  catch(reason){if(!current(target,version,operation.signal))return;if(reason instanceof ToolsOperationError&&reason.status===202){target.journal!.uncertain=true;journals.set(journalKey(target.journal!.serverId,target.journal!.name,target.realm),{...target.journal!});}else target.journal=null;fail(target,reason);}finally{if(current(target,version,operation.signal))target.busy=null;}
 }
 async function saveCredentials(){const target=view.value;if(!target?.server||target.server.auth_type!=='static_headers'||target.busy||target.journal||!editable.value)return;let payload;try{payload=mcpCredentialPayload(target.headers);}catch(reason){fail(target,reason);return;}const context=snapshot(),version=generation,operation=request=new AbortController();target.busy='credentials';target.error='';target.message='';target.journal={kind:'credential',serverId:target.server.id,name:target.server.name,accepted:false,uncertain:false};
  try{const ack=await options.repository().upsertMcpCredential(context,target.server.id,payload,operation.signal);target.journal.accepted=true;target.journal.credentialAck=ack;if(!current(target,version,operation.signal))return;target.server=withCredential(target.server,ack);target.savedEpoch++;clearHeaders(target);journals.set(journalKey(target.server.id,target.server.name,target.realm),{...target.journal});try{await readBack(target,version,operation.signal);}catch(reason){if(current(target,version,operation.signal))target.error='Credentials saved but unconfirmed after refresh. '+(reason instanceof Error?reason.message:'Readback failed.');}}
  catch(reason){if(!current(target,version,operation.signal))return;if(reason instanceof ToolsOperationError&&reason.status===202){target.journal!.uncertain=true;clearHeaders(target);journals.set(journalKey(target.journal!.serverId,target.journal!.name,target.realm),{...target.journal!});}else target.journal=null;fail(target,reason);}finally{if(payload.payload?.headers)for(const key of Object.keys(payload.payload.headers as Record<string,string>))delete(payload.payload.headers as Record<string,string>)[key];if(current(target,version,operation.signal))target.busy=null;}
 }
 async function refresh(){const target=view.value;if(!target?.journal||target.busy)return;const version=generation,operation=request=new AbortController();target.busy='refresh';target.error='';try{await readBack(target,version,operation.signal);}catch(reason){if(current(target,version,operation.signal))fail(target,reason);}finally{if(current(target,version,operation.signal))target.busy=null;}}
 onBeforeUnmount(()=>{alive=false;invalidate();});
 function oauthBusy(value:boolean){if(view.value&&(!view.value.busy||view.value.busy==='oauth'))view.value.busy=value?'oauth':null;}
 function externalBusy(expected:McpEditorView,value:'test'|'delete'|null){if(view.value===expected)expected.busy=value;}
 function externalLock(expected:McpEditorView,reason:string|null){if(view.value===expected){expected.externalLockReason=reason;}}
 function adopt(expected:McpEditorView,server:McpServer){if(view.value===expected&&expected.server?.id===server.id)expected.server=structuredClone(server);}
 async function removed(expected: McpEditorView) {
  if (view.value !== expected) return;
  const active = toolsActiveElement();
  const ownsFocus = !active || active === document.body || document.getElementById('mcp-server-panel')?.contains(active);
  const restoreFocus = options.prepareCloseFocus(() => expected.fallback, () => !view.value && options.key() === expected.contextKey, ownsFocus ? null : active);
  clearHeaders(expected);
  generation++;
  request?.abort();
  request = null;
  view.value = null;
  leaveOpen.value = false;
  leaveResolve?.(false);
  leaveResolve = null;
  await nextTick();
  await restoreFocus?.();
 }
 function clearSecrets(expected:McpEditorView){if(view.value===expected)clearHeaders(expected);}
 return{clearSecrets,externalBusy,externalLock,adopt,removed,oauthBusy,view,editable,dirty,leaveOpen,leaveReturn,open,change,clear,save,changeHeader,addHeader,removeHeader,close,decide,create,saveServer,saveCredentials,refresh,invalidate};
}

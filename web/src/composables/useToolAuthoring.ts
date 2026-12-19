import {computed,nextTick,onBeforeUnmount,reactive,ref,shallowRef,watch} from 'vue';
import type { Artifact } from "../lib/responses/artifacts.ts";
import type {ToolsOperationContext,ToolsRepository} from '../lib/tools-repository';
import {oauthIdentity} from '../lib/mcp-oauth';
import {toolsResourceKey} from '../lib/tools-workspace';
import {ToolsOperationError} from '../lib/tool-settings';
import {settleToolsFocus} from '../lib/tools-focus';
import {TOOL_AUTHORING_PREFILL,TOOL_AUTHORING_PROMPT,toolDraftContent,toolDraftErrors,toolDraftFingerprint,toolDraftForm,toolRegistrationPayload} from '../lib/tool-authoring';
import type {ToolAuthoringConversation,ToolAuthoringIntent,ToolDraftContent,ToolDraftField,ToolDraftForm,ToolDraftRef} from '../lib/tool-authoring';

type Phase='resolving-validation'|'validating'|'saving-content'|'resolving-registration'|'registering'|'saving-state'|'refreshing'|null;
interface RegistrationJournal{owner:string;artifactId:string;toolId:string|null;name:string;stage:'registration'|'state'|'catalog';unknown:boolean;stateRejected:boolean;createdAt:string}
interface ContentJournal{owner:string;artifactId:string;digest:string;accepted:boolean}
export interface ToolDraftView{identity:number;owner:string;ref:ToolDraftRef;artifact:Artifact|null;form:ToolDraftForm|null;baseline:string;revision:number;load:'loading'|'ready'|'error';loadError:string;phase:Phase;error:string;fields:Record<string,string>;notice:string;proof:{fingerprint:string;agentId:string;revision:number}|null;permissionBlocked:boolean;contentFailed:boolean;contentJournal:ContentJournal|null;journal:RegistrationJournal|null}
interface Operations{read:AbortController|null;content:AbortController|null;validation:AbortController|null;registration:AbortController|null;timer:ReturnType<typeof setTimeout>|null}
interface Options{context:()=>ToolsOperationContext|null;search:()=>string;repository:()=>ToolsRepository;resolveContext:(signal:AbortSignal)=>Promise<ToolsOperationContext>;consume:(conversationId:string|null)=>void;returnToTools:()=>void;focus:(field:ToolDraftField)=>void}
const registrations=new Map<string,RegistrationJournal>(),contents=new Map<string,ContentJournal>();
const key=(owner:string,id:string)=>JSON.stringify([JSON.parse(owner)[2]??owner,'draft_tool',id]);
const owner=(context:ToolsOperationContext)=>JSON.stringify([context.key,oauthIdentity(context),toolsResourceKey(context)]);
const rawKey=(form:ToolDraftForm)=>JSON.stringify(form);
const digest=async(content:ToolDraftContent)=>Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(toolDraftFingerprint(content))))).map(byte=>byte.toString(16).padStart(2,'0')).join('');
export function useToolAuthoring(options:Options){
 const conversation=shallowRef<ToolAuthoringConversation|null>(null),selected=shallowRef<ToolDraftView|null>(null),chatBusy=ref(false),chatError=ref(''),chatUnknown=ref(false),chatNotice=ref('');
 const retryTarget=shallowRef<{kind:'read';id:string}|{kind:'send';intent:ToolAuthoringIntent}|null>(null);
 const leaveOpen=ref(false),leaveReturn=shallowRef<HTMLElement|null>(null);
 const views=new Map<string,ToolDraftView>(),operations=new WeakMap<ToolDraftView,Operations>(),autoOpened=new Set<string>(),consumed=new Set<string>();
 let alive=true,identity=0,chatEpoch=0,initializedOwner='',chatRequest:AbortController|null=null,pendingLeave:{action:()=>void;resolve:(accepted:boolean)=>void;owner:string}|null=null;
 const contextOwner=computed(()=>options.context()?owner(options.context()!):'');
 const writable=computed(()=>{const context=options.context();return Boolean(context?.host.state==='ready'&&context.host.permissions.manage&&context.host.configurationScope!=='override');});
 const created=(view:ToolDraftView)=>Boolean(view.artifact?.state.created===true||typeof view.artifact?.state.tool_id==='string');
 const dirty=(view:ToolDraftView|null=selected.value)=>Boolean(view?.form&&rawKey(view.form)!==view.baseline&&!created(view));
 const writing=(view:ToolDraftView|null=selected.value)=>Boolean(view&&['saving-content','resolving-registration','registering','saving-state','refreshing'].includes(view.phase??''));
 const requiresLeaveGuard=computed(()=>chatBusy.value||writing()||dirty());
 const editable=computed(()=>Boolean(writable.value&&selected.value?.form&&!created(selected.value)&&!selected.value.journal&&!selected.value.permissionBlocked&&(!selected.value.contentJournal||selected.value.phase==='saving-content')&&!['resolving-registration','registering','saving-state','refreshing'].includes(selected.value.phase??'')));
 const canValidate=computed(()=>Boolean(editable.value&&!selected.value?.phase&&!selected.value?.contentJournal&&options.context()?.host.authoring?.validate!==false));
 const canSave=computed(()=>{const view=selected.value,content=view?.form?toolDraftContent(view.form):null;return Boolean(editable.value&&view?.ref.persistable&&!view.phase&&!view.contentJournal&&content&&!Object.keys(toolDraftErrors(view.form!)).length&&view.proof?.fingerprint===toolDraftFingerprint(content)&&view.proof.revision===view.revision&&options.context()?.host.authoring?.register!==false);});
 const availableMessage=computed(()=>!writable.value?'Tool authoring is read-only in this workspace.':selected.value&&!selected.value.ref.persistable?'This inline tool preview cannot be created until it is saved as an artifact.':options.context()?.host.authoring?.register===false?'Tool registration is unavailable in this workspace.':'');
 const current=(view:ToolDraftView,signal?:AbortSignal)=>alive&&selected.value===view&&contextOwner.value===view.owner&&!signal?.aborted;
 const state=(view:ToolDraftView)=>operations.get(view)!;
 function cancelTimer(view:ToolDraftView){const operation=state(view);if(operation.timer!==null)clearTimeout(operation.timer);operation.timer=null;}
 function invalidate(){chatEpoch++;chatRequest?.abort();chatRequest=null;chatBusy.value=false;conversation.value=null;chatError.value='';chatUnknown.value=false;chatNotice.value='';retryTarget.value=null;autoOpened.clear();consumed.clear();for(const view of views.values()){cancelTimer(view);for(const request of [state(view).read,state(view).content,state(view).validation,state(view).registration])request?.abort();view.form=null;view.artifact=null;}views.clear();selected.value=null;leaveOpen.value=false;pendingLeave?.resolve(false);pendingLeave=null;}
 watch(contextOwner,()=>{invalidate();initializedOwner='';void initialize();});
 watch(()=>[options.context()?.host.state,options.context()?.host.permissions.manage,options.context()?.host.configurationScope,options.context()?.host.authoring?.register,options.context()?.host.mainAgentId].join('|'),()=>{const view=selected.value;if(!view)return;if(!writable.value){view.proof=null;view.permissionBlocked=true;cancelTimer(view);state(view).validation?.abort();}else if(view.proof&&view.proof.agentId!==options.context()?.host.mainAgentId)view.proof=null;});
 watch(()=>new URLSearchParams(options.search()).get('conversation'),id=>{if(id&&id!==conversation.value?.conversation_id)void initialize();});
 async function initialize(){
  const context=options.context();if(!context||context.host.state!=='ready'||!alive)return;
  const params=new URLSearchParams(options.search()),id=params.get('conversation');if(initializedOwner===contextOwner.value&&(!id||conversation.value?.conversation_id===id))return;initializedOwner=contextOwner.value;
  if(id){await readConversation(id);return;}if(params.get('prefill')===TOOL_AUTHORING_PREFILL&&!consumed.has(TOOL_AUTHORING_PREFILL)){consumed.add(TOOL_AUTHORING_PREFILL);options.consume(null);await send({id:TOOL_AUTHORING_PREFILL,text:TOOL_AUTHORING_PROMPT,autoSend:true});}
 }
 async function acceptConversation(value:ToolAuthoringConversation){
  conversation.value=value;options.consume(value.conversation_id);let open:ToolDraftRef|null=null;
  for(const reference of value.artifacts){const previous=views.get(reference.id);if(previous&&previous.ref.version!==reference.version){previous.ref=reference;if(selected.value===previous&&!dirty(previous)&&!previous.phase)void loadArtifact(previous);}
   const token=reference.id+':'+reference.version;if(reference.complete&&!autoOpened.has(token)){autoOpened.add(token);if(!previous||selected.value?.ref.id!==reference.id)open=reference;}}
  if(open)await openArtifact(open);
 }
 async function send(intent:ToolAuthoringIntent){
  const context=options.context();if(!context||!writable.value||chatBusy.value||chatUnknown.value||options.context()?.host.authoring?.send===false)return;
  const captured=owner(context),version=++chatEpoch,request=chatRequest=new AbortController();
  chatBusy.value=true;chatError.value='';chatNotice.value='';retryTarget.value=null;
  try{const value=await options.repository().sendAuthoringMessage(context,conversation.value?.conversation_id??null,intent,request.signal);if(!alive||version!==chatEpoch||contextOwner.value!==captured||request.signal.aborted)return;chatBusy.value=false;await acceptConversation(value);}
  catch(error){
   if(!alive||version!==chatEpoch||contextOwner.value!==captured||request.signal.aborted)return;
   const status=error instanceof ToolsOperationError?error.status:null;
   chatUnknown.value=status===202;
   if(status!==202&&status!==501)retryTarget.value={kind:'send',intent};
   chatError.value=chatUnknown.value?'The message outcome is unknown. It has not been sent again.':error instanceof Error?error.message:'Could not send the authoring message.';
  }
  finally{if(alive&&version===chatEpoch&&contextOwner.value===captured)chatBusy.value=false;}
 }
 async function readConversation(id:string){
  const context=options.context();if(!context||chatBusy.value)return;
  const captured=owner(context),version=++chatEpoch,request=chatRequest=new AbortController();
  chatBusy.value=true;chatError.value='';retryTarget.value=null;
  try{const value=await options.repository().readAuthoringConversation(context,id,request.signal);if(alive&&version===chatEpoch&&contextOwner.value===captured&&!request.signal.aborted){chatBusy.value=false;await acceptConversation(value);}}
  catch(error){
   if(!alive||version!==chatEpoch||contextOwner.value!==captured||request.signal.aborted)return;
   if(error instanceof ToolsOperationError&&error.status===501){chatError.value=error.message;return;}
   retryTarget.value={kind:'read',id};
   chatError.value='Couldn’t load the authoring conversation.';
  }
  finally{if(alive&&version===chatEpoch)chatBusy.value=false;}
 }
 async function sendText(text:string){if(text.trim())await send({id:crypto.randomUUID(),text:text.trim(),autoSend:false});}
 async function retryChat(){
  const target=retryTarget.value;
  if(target?.kind==='read')await readConversation(target.id);
  else if(target?.kind==='send')await send(target.intent);
 }
 function makeView(reference:ToolDraftRef):ToolDraftView{
  const view=reactive({identity:++identity,owner:contextOwner.value,ref:reference,artifact:null,form:null,baseline:'',revision:0,load:'loading',loadError:'',phase:null,error:'',fields:{},notice:'',proof:null,permissionBlocked:false,contentFailed:false,contentJournal:contents.get(key(contextOwner.value,reference.id))??null,journal:registrations.get(key(contextOwner.value,reference.id))??null}) as ToolDraftView;
  operations.set(view,{read:null,content:null,validation:null,registration:null,timer:null});views.set(reference.id,view);return view;
 }
 async function openArtifact(reference:ToolDraftRef,origin?:HTMLElement){
  if(!reference.complete)return false;if(selected.value?.ref.id===reference.id)return true;
  return requestLeave(()=>{const previous=selected.value;if(previous){cancelTimer(previous);state(previous).read?.abort();state(previous).validation?.abort();previous.phase=null;previous.proof=null;}const view=views.get(reference.id)??makeView(reference);view.ref=reference;selected.value=view;void loadArtifact(view);},origin);
 }
 async function loadArtifact(view=selected.value){
  const context=options.context();if(!view||!context||writing(view))return;const request=state(view).read=new AbortController();view.load='loading';view.loadError='';
  try{const artifact=view.ref.persistable?await options.repository().readArtifact(context,view.ref.id,request.signal):view.ref.seed;if(!artifact)throw new Error();if(!current(view,request.signal))return;view.artifact=artifact;if(!dirty(view)||!view.form){view.form=toolDraftForm(artifact);view.baseline=rawKey(view.form);view.proof=null;}view.load='ready';view.error=view.journal?(view.journal.toolId?'The tool was created but remains unconfirmed. Check saved tool before any further registration.':'The previous tool creation outcome remains unconfirmed. Check saved tool before any further registration.'):view.contentJournal?'A previous draft save needs readback before another write.':'';view.fields={};view.notice=created(view)?'Created. This tool draft is read-only.':'';}
  catch{if(current(view,request.signal)){view.load='error';view.loadError='The tool draft could not be read. Retry this draft.';}}
 }
 function change(field:ToolDraftField,value:string|boolean){
  const view=selected.value;if(!view?.form||!editable.value)return;if(field==='approval')view.form.approval=value===true;else view.form[field]=String(value);if(field==='name')view.form.exportName=String(value);view.revision++;view.proof=null;view.fields={};view.error='';view.contentFailed=false;view.notice='Unsaved draft changes.';schedule(view);
 }
 function schedule(view:ToolDraftView){cancelTimer(view);if(!dirty(view)||view.journal||view.contentJournal||!writable.value)return;state(view).timer=setTimeout(()=>{state(view).timer=null;if(current(view)&&!view.phase)void persist(view);},600);}
 async function confirmContent(view:ToolDraftView,context:ToolsOperationContext,request:AbortController){
  const journal=view.contentJournal;if(!journal)return false;const artifact=await options.repository().readArtifact(context,view.ref.id,request.signal),content=toolDraftContent(toolDraftForm(artifact));if(!content||await digest(content)!==journal.digest)throw new Error('The saved draft does not yet match this operation.');if(!current(view,request.signal))return false;
  contents.delete(key(view.owner,view.ref.id));view.contentJournal=null;view.artifact=artifact;const local=view.form?toolDraftContent(view.form):null,matched=Boolean(local&&await digest(local)===journal.digest);if(!current(view,request.signal))return false;if(view.form&&matched)view.baseline=rawKey(view.form);else view.baseline=rawKey(toolDraftForm(artifact));view.notice=dirty(view)?'Unsaved draft changes.':'Draft saved.';view.error='';return true;
 }
 async function persist(view=selected.value){
  const context=options.context();if(!view?.form||!context||view.phase||view.journal||view.contentJournal||!dirty(view)||!editable.value)return !dirty(view);
  const content=toolDraftContent(view.form);if(!content){view.fields={args_schema:'Enter a valid JSON object for the argument schema.'};view.error='The generated argument schema is invalid. Local changes are unsaved.';return false;}
  cancelTimer(view);if(!view.ref.persistable){if(view.artifact)view.artifact.content=content;view.baseline=rawKey(view.form);view.notice='Inline preview updated locally.';return true;}
  const request=state(view).content=new AbortController(),journal:ContentJournal={owner:view.owner,artifactId:view.ref.id,digest:await digest(content),accepted:false};if(!current(view,request.signal)||!writable.value)return false;view.contentJournal=journal;contents.set(key(view.owner,view.ref.id),journal);view.phase='saving-content';view.error='';view.contentFailed=false;view.notice='';
  try{await options.repository().updateArtifactContent(context,view.ref.id,content,request.signal);journal.accepted=true;contents.set(key(view.owner,view.ref.id),journal);if(!current(view,request.signal))return false;return await confirmContent(view,context,request);}
  catch(error){if(!current(view,request.signal))return false;if(!journal.accepted&&!(error instanceof ToolsOperationError&&error.status===202)&&!request.signal.aborted){contents.delete(key(view.owner,view.ref.id));view.contentJournal=null;}view.contentFailed=!view.contentJournal;view.error=journal.accepted||view.contentJournal?'Draft save is unconfirmed. Check draft save before another write.':'Could not save the draft. Local changes remain unsaved.';if(error instanceof ToolsOperationError&&error.status===403){view.permissionBlocked=true;view.proof=null;}return false;}
  finally{if(current(view,request.signal)){view.phase=null;if(!view.error&&dirty(view))schedule(view);}}
 }
 async function refreshContent(){const view=selected.value,context=options.context();if(!view?.contentJournal||!context||view.phase)return;const request=state(view).content=new AbortController();view.phase='refreshing';view.error='';try{await confirmContent(view,context,request);}catch{if(current(view,request.signal))view.error='Draft save remains unconfirmed. The content write has not been repeated.';}finally{if(current(view,request.signal)){view.phase=null;if(!view.error&&dirty(view))schedule(view);}}}
 async function resolveAgent(view:ToolDraftView,request:AbortController){const context=await options.resolveContext(request.signal);if(!current(view,request.signal)||owner(context)!==view.owner)throw new Error('The workspace changed.');if(context.host.state!=='ready'||!context.host.permissions.manage||context.host.configurationScope==='override')throw new ToolsOperationError('Tool authoring is unavailable in this workspace.',403);if(!context.host.mainAgentId?.trim())throw new Error('No AgentFlow agent is available for this tool.');return{context,agentId:context.host.mainAgentId};}
 async function validate(){
  const view=selected.value;if(!view?.form||!canValidate.value)return;cancelTimer(view);view.fields=toolDraftErrors(view.form);view.error='';view.proof=null;if(Object.keys(view.fields).length){view.error=Object.values(view.fields).join(' ');await nextTick();if(current(view))options.focus(view.fields.name?'name':view.fields.description?'description':view.fields.function_code?'code':view.fields.args_schema?'schema':'name');return;}
  const content=toolDraftContent(view.form)!,revision=view.revision,fingerprint=toolDraftFingerprint(content),request=state(view).validation=new AbortController();view.phase='resolving-validation';view.notice='';
  try{const {context,agentId}=await resolveAgent(view,request);if(context.host.authoring?.validate===false)throw new Error('Tool validation is unavailable.');if(!current(view,request.signal)||view.revision!==revision||!writable.value)return;view.phase='validating';const result=await options.repository().validateAuthoringTool(context,agentId,toolRegistrationPayload(content),request.signal);if(!current(view,request.signal)||view.revision!==revision||!writable.value||options.context()?.host.mainAgentId!==agentId)return;if(!result.valid||result.unavailable){view.fields=Object.fromEntries(result.errors.map(error=>[error.field,error.message]));view.error=result.unavailable?'Tool validation is unavailable. Please retry.':result.errors.map(error=>error.message).join(' ')||'Correct the highlighted fields and validate again.';return;}view.proof={fingerprint,agentId,revision};view.notice='Structure validated. Execution has not been tested.';}
  catch(error){if(current(view,request.signal)&&view.revision===revision){view.error=error instanceof Error?error.message:'Tool validation is unavailable. Please retry.';if(error instanceof ToolsOperationError&&error.status===403)view.permissionBlocked=true;}}
  finally{if(current(view,request.signal)){view.phase=null;if(dirty(view))schedule(view);}}
 }
 function rememberRegistration(view:ToolDraftView,journal:RegistrationJournal){registrations.set(key(journal.owner,journal.artifactId),{...journal});if(current(view))view.journal={...journal};}
 async function createdReadback(view:ToolDraftView,context:ToolsOperationContext,request:AbortController,returnWhenReady:boolean){
  const journal=view.journal;if(!journal)return false;const [artifact,rows]=await Promise.all([options.repository().readArtifact(context,view.ref.id,request.signal),options.repository().list('tools',request.signal,{...context.host,contextKey:context.key})]);if(!current(view,request.signal))return false;view.artifact=artifact;
  const marked=artifact.state.created===true&&typeof artifact.state.tool_id==='string'?artifact.state.tool_id:null;
  if(!journal.toolId&&marked){journal.toolId=marked;journal.stage='catalog';journal.unknown=false;rememberRegistration(view,journal);}
  if(!journal.toolId||marked!==journal.toolId||!rows.some(row=>row.id===journal.toolId))throw new Error('The created tool identity or marker is not confirmed.');
  view.notice='Created. The saved tool is verified in the catalog.';view.error='';view.proof=null;registrations.delete(key(view.owner,view.ref.id));view.journal=null;if(returnWhenReady)options.returnToTools();return true;
 }
 async function writeCreatedState(view:ToolDraftView,context:ToolsOperationContext,request:AbortController){
  const journal=view.journal,latest=options.context();if(!journal?.toolId)return;if(!latest||owner(latest)!==view.owner||!writable.value||latest.host.authoring?.updateState===false){view.error='The tool was created but remains unconfirmed. The Created marker cannot be saved in this workspace.';return;}context=latest;let acknowledged=false;view.phase='saving-state';journal.stage='state';journal.unknown=true;journal.stateRejected=false;rememberRegistration(view,journal);
  try{const artifact=await options.repository().updateArtifactState(context,view.ref.id,{created:true,created_at:journal.createdAt,tool_id:journal.toolId},request.signal);acknowledged=true;journal.unknown=false;journal.stage='catalog';rememberRegistration(view,journal);if(!current(view,request.signal))return;view.artifact=artifact;view.phase='refreshing';await createdReadback(view,context,request,true);}
  catch(error){if(!acknowledged&&error instanceof ToolsOperationError&&error.status!==202&&!request.signal.aborted){journal.unknown=false;journal.stateRejected=true;journal.stage='state';rememberRegistration(view,journal);}if(current(view,request.signal))view.error='The tool was created but remains unconfirmed. Check saved tool to review the remaining marker or catalog step.';}
 }
 async function save(){
  const view=selected.value;if(!view?.form||!canSave.value)return;cancelTimer(view);const proof=view.proof!;if(dirty(view)&&!await persist(view))return;if(!current(view)||!view.form||view.contentJournal)return;
  const content=toolDraftContent(view.form)!;if(toolDraftFingerprint(content)!==proof.fingerprint||view.revision!==proof.revision)return;const request=state(view).registration=new AbortController();view.phase='resolving-registration';view.error='';view.notice='';let journal:RegistrationJournal|null=null;
  try{const {context,agentId}=await resolveAgent(view,request);if(context.host.authoring?.register===false)throw new Error('Tool registration is unavailable.');if(agentId!==proof.agentId)throw new Error('The target agent changed. Validate this tool again.');if(!current(view,request.signal)||view.revision!==proof.revision)return;
   journal={owner:view.owner,artifactId:view.ref.id,toolId:null,name:content.name,stage:'registration',unknown:true,stateRejected:false,createdAt:new Date().toISOString()};rememberRegistration(view,journal);view.phase='registering';
   const receipt=await options.repository().registerTool(context,agentId,toolRegistrationPayload(content),request.signal);journal.toolId=receipt.id;journal.stage='state';journal.unknown=false;rememberRegistration(view,journal);if(!current(view,request.signal))return;view.proof=null;await writeCreatedState(view,context,request);
  }catch(error){if(!current(view,request.signal))return;if(journal&&(error instanceof ToolsOperationError&&error.status===202||request.signal.aborted)){view.proof=null;view.error='The tool may have been created but remains unconfirmed. Check saved tool before any further registration.';}else{if(journal)registrations.delete(key(view.owner,view.ref.id));view.journal=null;view.error=error instanceof Error?error.message:'Could not register this tool. The draft remains available.';if(error instanceof ToolsOperationError&&error.status===403){view.permissionBlocked=true;view.proof=null;}}}
  finally{if(current(view,request.signal))view.phase=null;}
 }
 async function recoverRegistration(finish=false){
  const view=selected.value;if(!view?.journal||view.phase)return;const request=state(view).registration=new AbortController();view.phase='refreshing';view.error='';
  try{const context=await options.resolveContext(request.signal);if(!current(view,request.signal)||owner(context)!==view.owner||context.host.state!=='ready')return;if(await createdReadback(view,context,request,view.journal.stage==='catalog'))return;if(finish&&view.journal?.toolId&&view.journal.stateRejected&&!view.journal.unknown)await writeCreatedState(view,context,request);}
  catch{if(!current(view,request.signal))return;if(finish&&view.journal?.toolId&&view.journal.stateRejected&&!view.journal.unknown){try{const context=await options.resolveContext(request.signal);if(current(view,request.signal)&&owner(context)===view.owner)await writeCreatedState(view,context,request);}catch{if(current(view,request.signal))view.error='The tool was created but remains unconfirmed. The registration has not been repeated.';}}else view.error=view.journal?.toolId?'The tool was created but remains unconfirmed. Review its saved artifact and catalog; registration has not been repeated.':'The tool creation outcome remains unconfirmed. Review its saved artifact and catalog; registration has not been repeated.';}
  finally{if(current(view,request.signal))view.phase=null;}
 }
 async function requestLeave(action:()=>void,origin?:HTMLElement):Promise<boolean>{
  if(chatBusy.value||writing()){chatNotice.value='Finish the pending authoring operation before leaving.';return false;}
  const view=selected.value;if(dirty(view)){if(pendingLeave)return false;leaveReturn.value=origin??(document.activeElement instanceof HTMLElement?document.activeElement:null);leaveOpen.value=true;return new Promise(resolve=>pendingLeave={action,resolve,owner:contextOwner.value});}action();return true;
 }
 function decideLeave(discard:boolean){const pending=pendingLeave;pendingLeave=null;leaveOpen.value=false;if(!pending)return;if(!discard||pending.owner!==contextOwner.value){pending.resolve(false);return;}const view=selected.value;if(view?.artifact){cancelTimer(view);view.form=toolDraftForm(view.artifact);view.baseline=rawKey(view.form);view.proof=null;view.error='';view.fields={};}pending.action();pending.resolve(true);}
 async function closeArtifact(origin?:HTMLElement){return requestLeave(()=>{const view=selected.value;if(!view)return;state(view).read?.abort();state(view).validation?.abort();view.phase=null;selected.value=null;void nextTick().then(()=>settleToolsFocus(document.getElementById('authoring-draft-'+view.ref.id),true,()=>alive&&!selected.value&&contextOwner.value===view.owner));},origin);}
 onBeforeUnmount(()=>{alive=false;invalidate();});
 void initialize();
 return{conversation,selected,chatBusy,chatError,chatUnknown,chatNotice,retryTarget,leaveOpen,leaveReturn,requiresLeaveGuard,writable,editable,canValidate,canSave,availableMessage,created,dirty,writing,sendText,retryChat,openArtifact,closeArtifact,loadArtifact,change,persist,refreshContent,validate,save,recoverRegistration,requestLeave,decideLeave,initialize};
}

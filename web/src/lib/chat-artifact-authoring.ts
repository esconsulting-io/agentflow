import {createArtifactRendererDraftSession} from '@es-agentflow/acorn-ui-core';
import type {ArtifactRendererDraftSession,ArtifactRendererDraftSource} from '@es-agentflow/acorn-ui-core';
import type {ArtifactAuthoringBridge,ArtifactAuthoringHost,ArtifactAuthoringIntent,ArtifactAuthoringRequest,ArtifactDraftOccurrence} from './artifact-authoring';

export interface AuthoringTurn {id:string;text:string;response:string;status:'pending'|'completed'|'cancelled'|'failed';error:string;occurrences:ArtifactDraftOccurrence[];}
export interface ChatArtifactAuthoringOptions {
 currentContextKey():string;
 acceptLaunch(intentId:string):boolean;
 navigateToChat():void|Promise<void>;
}
const identity=(value:ArtifactDraftOccurrence)=>JSON.stringify([value.artifactId,value.conversationId,value.attemptId,value.occurrenceId]);
const source=(value:ArtifactDraftOccurrence):ArtifactRendererDraftSource=>value.discarded?{draft:value.draft,status:'discarded'}:({draft:value.draft,status:value.finalized?'saved':'draft',...(value.finalized?{receipt:{resourceId:value.savedType?.id??null,assignment:'needed',recorded:false}}:{})});
export function createChatArtifactAuthoring(options:ChatArtifactAuthoringOptions){
 const listeners=new Set<()=>void>(),requests=new Set<AbortController>(),rendererRequests=new Set<AbortController>(),accepted=new Set<string>();
 let alive=true,epoch=0,selectionEpoch=0,host:ArtifactAuthoringHost|null=null,sendRequest:AbortController|undefined,returning=false;
 const state:{intent:ArtifactAuthoringIntent|null;conversationId:string|null;turns:AuthoringTurn[];seedPending:boolean;draft:string;selected:ArtifactDraftOccurrence|null;selectionRequest:ArtifactDraftOccurrence|null;session:ArtifactRendererDraftSession|null;loading:boolean;message:string;recovery:'draft'|'artifact'|'conflict'|null;draftActionBusy:boolean;leaveOpen:boolean}={intent:null,conversationId:null,turns:[],seedPending:false,draft:'',selected:null,selectionRequest:null,session:null,loading:false,message:'',recovery:null,draftActionBusy:false,leaveOpen:false};
 let unsubscribe:(()=>void)|undefined,pendingLeave:{accept:()=>void;decline:()=>void}|undefined;
 const changed=()=>{if(alive)for(const listener of listeners)listener();};
 const current=()=>alive&&state.intent?.contextKey===options.currentContextKey();
 const running=()=>state.turns.some(turn=>turn.status==='pending');
 const pendingWrite=()=>!returning&&(!!state.session?.state.busy||state.draftActionBusy);
 const contextBlocked=()=>pendingWrite()||state.recovery==='draft'||state.recovery==='artifact'||state.session?.state.status==='unknown';
 const requiresLeave=()=>!returning&&(!!state.session?.state.dirty||!!state.draft.trim()||running()||pendingWrite()||!!state.recovery);
 const stopStream=()=>{sendRequest?.abort();sendRequest=undefined;for(const turn of state.turns)if(turn.status==='pending')turn.status='cancelled';};
 const retireRendererRequests=()=>{selectionEpoch++;for(const token of rendererRequests)token.abort();rendererRequests.clear();};
 const retireSession=()=>{retireRendererRequests();unsubscribe?.();unsubscribe=undefined;state.session?.dispose();state.session=null;};
 const retire=()=>{epoch++;stopStream();for(const request of requests)request.abort();requests.clear();retireSession();pendingLeave?.decline();pendingLeave=undefined;state.leaveOpen=false;state.loading=false;state.draftActionBusy=false;};
 function request(renderer=false){
  if(!current()||!host)throw Error('The artifact workspace is no longer current.');
  const token=new AbortController(),generation=epoch,selection=selectionEpoch,intent=state.intent!,adapter=host!;requests.add(token);if(renderer)rendererRequests.add(token);
  const valid=()=>current()&&epoch===generation&&(!renderer||selection===selectionEpoch)&&!token.signal.aborted&&state.intent===intent;
  const value:ArtifactAuthoringRequest={signal:token.signal,get cancelled(){return !valid();}};
  return{token,intent,adapter,value,valid,done(){requests.delete(token);rendererRequests.delete(token);}};
 }
 async function guarded(action:()=>void|Promise<void>,editorOnly=false):Promise<boolean>{
  if(contextBlocked()){state.message=pendingWrite()?'Finish the current artifact action before leaving.':'Check the saved artifact outcome before leaving this conversation.';changed();return false;}
  if(!(editorOnly?!!state.session?.state.dirty||!!state.recovery:requiresLeave())){await action();return true;}
  if(pendingLeave)return false;
  return new Promise((resolve,reject)=>{pendingLeave={accept:()=>{pendingLeave=undefined;state.leaveOpen=false;stopStream();state.session?.cancel();state.draft='';changed();void Promise.resolve().then(action).then(()=>resolve(true),reject);},decline:()=>{pendingLeave=undefined;state.leaveOpen=false;changed();resolve(false);}};state.leaveOpen=true;changed();});
 }
 function updateOccurrence(value:ArtifactDraftOccurrence){
  for(const turn of state.turns){const index=turn.occurrences.findIndex(item=>identity(item)===identity(value));if(index>=0)turn.occurrences[index]=value;}
  state.selected=value;
 }
 function mountSession(value:ArtifactDraftOccurrence){
  retireSession();state.selected=value;state.selectionRequest=null;state.recovery=null;state.message='';
  if(!value.draft&&!value.finalized){changed();return;}
  let canonical:ArtifactDraftOccurrence|undefined;
  const selected=()=>state.selected!;
  const session=createArtifactRendererDraftSession({artifactId:identity(value),canEdit:value.canEdit,canSave:value.canSave,targetAgentLabel:'MainAgent'},source(value),{
   async save(_context,draft){
    if(state.recovery)throw Error('Check the saved draft before another write.');
    if(draft.kind!=='a2mdx')throw Error('This authoring host accepts A2MDX drafts.');
    const task=request(true);let replied=false;try{const result=await task.adapter.save(task.intent,selected(),{...draft,kind:'a2mdx'},task.value);replied=true;if(!task.valid())throw Error('Retired artifact request.');
     if(result.status!=='saved'){state.recovery=result.status==='unknown'?'draft':result.status==='conflict'?'conflict':null;state.message=result.message;changed();throw Error(result.message);}
     canonical=result.occurrence;updateOccurrence(canonical);
    }catch(error){if(task.valid()&&!replied){state.recovery='draft';state.message='Draft saving could not be confirmed. Check saved draft.';changed();throw Error(state.message);}throw error;}finally{task.done();}
   },
   async finalize(){const task=request(true);try{const result=await task.adapter.finalize(task.intent,selected(),task.value);if(!task.valid())return{status:'failed',message:'Retired artifact request.'};
    if(result.status!=='saved'){state.recovery=result.status==='unknown'?'artifact':null;state.message=result.message;changed();return{status:result.status==='rejected'?'failed':'unknown',message:result.message};}
    updateOccurrence(result.occurrence);return{status:'saved',resourceId:result.type.id};
   }catch(error){if(task.valid()){state.recovery='artifact';state.message='Artifact saving could not be confirmed. Check saved artifact.';changed();}throw error;}finally{task.done();}},
   async assign(){const task=request(true);try{const type=selected().savedType;if(!type)return{status:'failed',message:'The saved artifact identifier is unavailable.'};const result=await task.adapter.assign(task.intent,type,task.value);if(!task.valid())return{status:'failed',message:'Retired artifact request.'};if(result.status==='unknown'){state.recovery='artifact';state.message=result.message;changed();}return result.status==='assigned'?result:{status:result.status==='unknown'?'unknown':'failed',message:result.message};}finally{task.done();}},
   async record(){const task=request(true);try{const type=selected().savedType;if(!type)throw Error('The saved artifact identifier is unavailable.');await task.adapter.record(task.intent,selected(),type,task.value);}finally{task.done();}},
   async open(){const task=request(true);returning=true;changed();try{await task.adapter.returnToArtifacts(task.intent,task.value);}finally{returning=false;task.done();changed();}},
  });
  state.session=session;unsubscribe=session.subscribe(()=>{
   if(canonical&&!session.state.busy&&!session.state.dirty){const next=canonical;canonical=undefined;session.acceptSource(source(next));}
   changed();
  });changed();
 }
 const bridge:ArtifactAuthoringBridge={async launch(intent,adapter){
  if(!alive||intent.contextKey!==options.currentContextKey())throw Error('The artifact workspace changed before Chat accepted the request.');
  if(accepted.has(intent.id))return;
  const allowed=await guarded(()=>{
   if(intent.contextKey!==options.currentContextKey())throw Error('The artifact workspace changed.');
   if(!options.acceptLaunch(intent.id))throw Error('The artifact intake is no longer current.');
   retire();host=adapter;state.intent=intent;state.conversationId=null;state.turns=[];state.selected=null;state.selectionRequest=null;state.seedPending=true;state.draft=intent.prompt;state.message='';state.recovery=null;accepted.add(intent.id);changed();
  });if(allowed&&state.intent===intent&&current())await options.navigateToChat();
 }};
 async function deliver(turn:AuthoringTurn){
  const task=request();sendRequest=task.token;turn.status='pending';turn.response='';turn.error='';changed();
  try{const result=await task.adapter.send(task.intent,state.conversationId,{id:turn.id,text:turn.text},update=>{
   if(!task.valid()||sendRequest!==task.token||turn.status!=='pending')return;
   if(update.kind==='conversation')state.conversationId=update.conversationId;
   else if(update.kind==='text')turn.response=update.text;
   else {const item=update.occurrence,index=turn.occurrences.findIndex(value=>identity(value)===identity(item));if(index<0)turn.occurrences.push(item);else turn.occurrences[index]=item;
     if(state.selected?.artifactId===item.artifactId && state.selected.revision!==item.revision
       && !state.session?.state.editor && !pendingWrite() && !state.recovery)mountSession(item);
   }
   changed();
  },task.value);if(task.valid()&&sendRequest===task.token){state.conversationId=result.conversationId;turn.status='completed';}
  }catch(error){if(task.valid()){turn.status='failed';turn.error=error instanceof Error?error.message:'The response could not be completed.';}}
  finally{task.done();if(sendRequest===task.token)sendRequest=undefined;changed();}
 }
 return{
  kind:'artifact' as const,bridge,state,get running(){return running();},get pendingWrite(){return pendingWrite();},get contextBlocked(){return contextBlocked();},get requiresLeaveGuard(){return requiresLeave();},
  subscribe(listener:()=>void){listeners.add(listener);return()=>listeners.delete(listener);},
  setDraft(value:string){if(current()){state.draft=value;changed();}},
  send(text:string){if(!current()||running()||!text.trim())return false;const id=state.seedPending?state.intent!.id:crypto.randomUUID();state.seedPending=false;state.draft='';const turn:AuthoringTurn={id,text,response:'',status:'pending',error:'',occurrences:[]};state.turns.push(turn);void deliver(turn);return true;},
  stop(){stopStream();changed();},
  retry(){const turn=state.turns.at(-1);if(!current()||running()||!turn||!['failed','cancelled'].includes(turn.status))return;void deliver(turn);},
  async open(value:ArtifactDraftOccurrence){return guarded(async()=>{
   if(!current())return;retireSession();state.selected=null;state.selectionRequest=value;const task=request(true);state.loading=true;state.message='';changed();
   try{const accepted=await task.adapter.read(task.intent,value,task.value);if(task.valid()){state.loading=false;mountSession(accepted);}}catch(error){if(task.valid())state.message=error instanceof Error?error.message:'The artifact draft could not be loaded.';}finally{if(task.valid()){state.loading=false;changed();}task.done();}
  },true);},
  close(){return guarded(()=>{retireSession();state.selected=null;state.selectionRequest=null;state.message='';state.recovery=null;changed();},true);},
  async recover(){if(!current()||!state.selected||state.loading||pendingWrite())return;const task=request(true);state.loading=true;changed();try{const result=await task.adapter.read(task.intent,state.selected,task.value);if(task.valid()){state.loading=false;updateOccurrence(result);mountSession(result);}}catch(error){if(task.valid())state.message=error instanceof Error?error.message:'The saved outcome could not be confirmed.';}finally{task.done();if(task.valid()){state.loading=false;changed();}}},
  async discardDraft(){
   if(!current()||!state.selected?.canEdit||pendingWrite()||state.recovery||state.loading)return;
   const task=request(true);state.draftActionBusy=true;state.message='';changed();
   try{
    const saved=await task.adapter.discard(task.intent,state.selected,task.value);
    if(task.valid()){updateOccurrence(saved);mountSession(saved);}
   }catch{if(task.valid()){state.recovery='conflict';state.message='Discard could not be confirmed. Reload the draft to check.';}}
   finally{task.done();state.draftActionBusy=false;changed();}
  },
  async finalizeMalformed(){if(!current()||!state.selected||state.selected.finalized||!state.selected.canSave||state.draftActionBusy||state.recovery)return;const task=request();state.draftActionBusy=true;state.message='';changed();try{const result=await task.adapter.finalize(task.intent,state.selected,task.value);if(!task.valid())return;if(result.status!=='saved'){state.message=result.message;state.recovery=result.status==='unknown'?'artifact':null;return;}updateOccurrence(result.occurrence);mountSession(result.occurrence);if(state.session){await state.session.open();return;}const assignment=await task.adapter.assign(task.intent,result.type,task.value);if(!task.valid())return;if(assignment.status!=='assigned'){state.message=assignment.message;state.recovery=assignment.status==='unknown'?'artifact':null;return;}await task.adapter.record(task.intent,result.occurrence,result.type,task.value);if(task.valid())await task.adapter.returnToArtifacts(task.intent,task.value);}catch(error){if(task.valid())state.message=error instanceof Error?error.message:'Artifact saving could not be confirmed.';}finally{task.done();if(task.valid()){state.draftActionBusy=false;changed();}}},
  requestWorkspaceLeave(action:()=>void){return guarded(action);},
  keepEditing(){pendingLeave?.decline();},discardChanges(){pendingLeave?.accept();},
  newConversation(){return guarded(()=>{retire();state.intent=null;host=null;state.turns=[];state.selected=null;state.selectionRequest=null;state.draft='';state.seedPending=false;state.message='';state.recovery=null;changed();});},
  retireContext(){retire();state.intent=null;state.selected=null;state.selectionRequest=null;state.turns=[];state.draft='';state.recovery=null;changed();},
  dispose(){if(!alive)return;retire();alive=false;listeners.clear();},
 };
}
export type ChatArtifactAuthoring=ReturnType<typeof createChatArtifactAuthoring>;

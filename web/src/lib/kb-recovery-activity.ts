import {ref,shallowRef} from 'vue';
import {KbRecoverySessionError,KbRecoveryWriteError,sameKbRecoveryBinding,type KbRecoveryAction,type KbRecoveryOperation,type KbRecoveryRepository} from './kb-recovery.ts';
export interface KbRecoveryActivityEntry{key:string;contextKey:string;targetLabel:string;id:string;name:string;action:KbRecoveryAction;intentKey:string;before:KbRecoveryOperation;phase:'pending'|'accepted'|'rejected'|'conflict'|'forbidden'|'uncertain'|'resolved';ack:KbRecoveryOperation|null;current:KbRecoveryOperation|null;checking:boolean;message:string;readbackError:string|null}
export function createKbRecoveryActivity(){
 const entries=shallowRef<KbRecoveryActivityEntry[]>([]),retired=ref(false);const requests=new Map<string,AbortController>();let alive=true,actor:string|null=null;
 const find=(key:string)=>entries.value.find(entry=>entry.key===key);
 const update=(key:string,patch:Partial<KbRecoveryActivityEntry>)=>{if(alive)entries.value=entries.value.map(entry=>entry.key===key?{...entry,...patch}:entry);};
 function retire(){if(!alive)return;alive=false;for(const request of requests.values())request.abort();requests.clear();actor=null;entries.value=[];retired.value=true;}
 function observe(owner:string){if(!alive)return false;if(actor!==null&&owner!==actor){retire();return false;}actor=owner;return true;}
 function blocked(contextKey:string,id:string){return!alive||entries.value.some(entry=>entry.contextKey===contextKey&&entry.id===id&&(entry.checking||['pending','uncertain','conflict','forbidden'].includes(entry.phase)||entry.phase==='accepted'&&!entry.current));}
 const accepted=(action:KbRecoveryAction)=>action==='retry'?'Retry request accepted. Creation may still be processing.':action==='cancel'?'Cancel request accepted. Completion is determined by the current server state.':'Dismiss request accepted. Existing knowledge base content is retained.';
 async function run(contextKey:string,targetLabel:string,repository:KbRecoveryRepository,before:KbRecoveryOperation,action:KbRecoveryAction){
  if(!observe(before.owner)||blocked(contextKey,before.id)||!before.canAct||!before.allowedActions.includes(action))return;
  const key=crypto.randomUUID(),request=new AbortController();requests.set(key,request);
  const entry:KbRecoveryActivityEntry={key,contextKey,targetLabel,id:before.id,name:before.name,action,intentKey:crypto.randomUUID(),before:structuredClone(before),phase:'pending',ack:null,current:null,checking:false,message:'Checking the current operation before sending the action…',readbackError:null};
  entries.value=[...entries.value.filter(item=>item.contextKey!==contextKey||item.id!==before.id),entry];
  try{const result=await repository.act(entry.before,action,entry.intentKey,request.signal);if(!alive||!find(key)||!observe(result.ack.owner))return;update(key,{phase:'accepted',ack:result.ack,current:result.current,message:accepted(action),readbackError:result.readbackError});}
  catch(error){if(!alive||!find(key))return;if(error instanceof KbRecoverySessionError){retire();return;}const kind=error instanceof KbRecoveryWriteError?error.kind:'uncertain';update(key,{phase:kind,current:error instanceof KbRecoveryWriteError?error.current:null,message:kind==='uncertain'?'The action may have reached the service. Check current state; the action will not be repeated automatically.':kind==='conflict'?'The operation changed before this action. Review current state before choosing again.':kind==='forbidden'?'The service denied this action. Current operation details are retained for review.':'The action was rejected. Review current state before an explicit retry.'});}
  finally{requests.delete(key);}
 }
 async function check(key:string,repository:KbRecoveryRepository,contextKey:string){
  const entry=find(key);if(!alive||!entry||entry.contextKey!==contextKey||entry.checking||entry.phase==='pending')return;const request=new AbortController();requests.set(key,request);update(key,{checking:true,readbackError:null});
  try{const current=await repository.read(entry.id,request.signal);if(!alive||!find(key)||!observe(current.owner))return;if(!sameKbRecoveryBinding(entry.before,current)||entry.phase==='accepted'&&entry.ack!==null&&current.version<entry.ack.version)throw new KbRecoveryWriteError('conflict');const known=entry.phase==='accepted'&&entry.ack&&current.version>=entry.ack.version;update(key,{current,message:known?accepted(entry.action):'Current state is shown. It does not prove the previous action completed. Review it before choosing to use this state; no action was repeated.',readbackError:null});}
  catch(error){if(!alive||!find(key))return;if(error instanceof KbRecoverySessionError){retire();return;}update(key,{current:null,readbackError:'Couldn’t verify current operation state. No action was repeated.'});}
  finally{requests.delete(key);if(alive)update(key,{checking:false});}
 }
 async function adopt(key:string,repository:KbRecoveryRepository,contextKey:string){
  const entry=find(key);if(!alive||!entry||!entry.current||entry.checking||entry.contextKey!==contextKey||entry.phase==='pending')return;const reviewed=structuredClone(entry.current),request=new AbortController();requests.set(key,request);update(key,{checking:true});
  try{const current=await repository.read(entry.id,request.signal);if(!alive||!find(key)||!observe(current.owner))return;if(!sameKbRecoveryBinding(entry.before,current))throw new KbRecoveryWriteError('conflict');if(JSON.stringify(current)!==JSON.stringify(reviewed)){update(key,{current,message:'The operation changed again. Review current state before using it.'});return;}update(key,{phase:'resolved',current,readbackError:null,message:'Using the current operation state. The previous action was not repeated.'});}
  catch(error){if(!alive||!find(key))return;if(error instanceof KbRecoverySessionError){retire();return;}update(key,{current:null,readbackError:'Couldn’t verify the reviewed state. Check current state again.'});}
  finally{requests.delete(key);if(alive)update(key,{checking:false});}
 }
 return{entries,retired,observe,blocked,run,check,adopt,retire};
}
export type KbRecoveryActivity=ReturnType<typeof createKbRecoveryActivity>;

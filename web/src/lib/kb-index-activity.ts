import {ref,shallowRef} from 'vue';
import {KbAvailabilitySessionError,sameKbAvailabilityBinding} from './kb-availability.ts';
import {KbIndexWriteError,type KbIndexRepository,type KbIndexSnapshot,type KbIndexReceipt,type KbIndexVerification} from './kb-index-recovery.ts';
export interface KbIndexEntry{key:string;contextKey:string;targetLabel:string;before:KbIndexSnapshot;phase:'sending'|'accepted'|'uncertain'|'rejected'|'forbidden'|'conflict'|'resolved';receipt:KbIndexReceipt|null;verification:KbIndexVerification|null;current:KbIndexSnapshot|null;checking:boolean;message:string;readbackError:string|null}
export const kbIndexNeedsReview=(entry:KbIndexEntry)=>['uncertain','forbidden','conflict'].includes(entry.phase)||entry.phase==='accepted'&&['unverified','failed','cancelled'].includes(entry.verification?.phase??'');
export const kbIndexNeedsDepartureGuard=(entry:KbIndexEntry)=>entry.phase==='sending'||entry.phase==='uncertain'||entry.phase==='accepted'&&['pending','unverified'].includes(entry.verification?.phase??'');
export function createKbIndexActivity(){
 const entries=shallowRef<KbIndexEntry[]>([]),retired=ref(false),requests=new Map<string,AbortController>();let alive=true,actor:string|null=null;
 const find=(key:string)=>entries.value.find(entry=>entry.key===key),update=(key:string,patch:Partial<KbIndexEntry>)=>{if(alive)entries.value=entries.value.map(entry=>entry.key===key?{...entry,...patch}:entry);};
 function retire(){if(!alive)return;alive=false;for(const request of requests.values())request.abort();requests.clear();entries.value=[];actor=null;retired.value=true;}
 function observe(owner:string){if(!alive)return false;if(actor!==null&&actor!==owner){retire();return false;}actor=owner;return true;}
 const blocked=(contextKey:string,id:string)=>!alive||entries.value.some(entry=>entry.contextKey===contextKey&&entry.before.detail.id===id&&(entry.checking||entry.phase==='sending'||kbIndexNeedsReview(entry)||entry.phase==='accepted'&&entry.verification?.phase==='pending'));
 async function run(contextKey:string,targetLabel:string,repository:KbIndexRepository,before:KbIndexSnapshot){
  if(!observe(before.detail.owner)||blocked(contextKey,before.detail.id)||!before.canStart)return;const key=crypto.randomUUID(),request=new AbortController();requests.set(key,request);const entry:KbIndexEntry={key,contextKey,targetLabel,before:structuredClone(before),phase:'sending',receipt:null,verification:null,current:null,checking:false,message:'Checking index settings, source identity and authority before submitting…',readbackError:null};entries.value=[...entries.value.filter(item=>item.contextKey!==contextKey||item.before.detail.id!==before.detail.id),entry];
  try{const result=await repository.start(before,request.signal);if(!alive||!find(key)||!observe(result.receipt.owner))return;update(key,{phase:'accepted',receipt:result.receipt,verification:result.verification,current:result.current,message:result.verification.message,readbackError:result.readbackError});}
  catch(error){if(!alive||!find(key))return;if(error instanceof KbAvailabilitySessionError){retire();return;}const phase=error instanceof KbIndexWriteError?error.kind:'uncertain',current=error instanceof KbIndexWriteError?error.current:null;if(current&&!observe(current.detail.owner))return;update(key,{phase,current,message:phase==='uncertain'?'The index request may have reached the service. Check current readiness; it will not be submitted again automatically.':phase==='conflict'?'Settings, sources or index state changed before submission. Review current readiness.':phase==='forbidden'?'Current authority does not permit this index action. Review current readiness.':'The index request was rejected. Review current readiness before an explicit new action.'});}
  finally{requests.delete(key);}
 }
 async function check(key:string,repository:KbIndexRepository,contextKey:string){
  const entry=find(key);if(!alive||!entry||entry.contextKey!==contextKey||entry.phase==='sending'||entry.checking)return;const request=new AbortController();requests.set(key,request);update(key,{checking:true,readbackError:null});
  try{if(entry.receipt){const result=await repository.check(entry.receipt,request.signal);if(!alive||!find(key)||result.current&&!observe(result.current.detail.owner))return;update(key,{...result,message:result.verification.message});}
   else{const current=await repository.read(entry.before.detail.id,request.signal);if(!alive||!find(key)||!observe(current.detail.owner))return;if(current.binding!==entry.before.binding||!sameKbAvailabilityBinding(entry.before.detail,current.detail))throw Error('Different context');update(key,{current,message:'Current readiness is shown. It does not establish how the previous request finished. No index request or retrieval was repeated.'});}
  }catch(error){if(!alive||!find(key))return;if(error instanceof KbAvailabilitySessionError){retire();return;}update(key,{current:null,readbackError:'Couldn’t verify the index job and current readiness. No request was repeated.'});}
  finally{requests.delete(key);if(alive)update(key,{checking:false});}
 }
 async function adopt(key:string,repository:KbIndexRepository,contextKey:string){
  const entry=find(key);if(!alive||!entry?.current||entry.contextKey!==contextKey||entry.checking||!kbIndexNeedsReview(entry))return;const reviewed=structuredClone(entry.current),request=new AbortController();requests.set(key,request);update(key,{checking:true,readbackError:null});
  try{const current=await repository.read(entry.before.detail.id,request.signal);if(!alive||!find(key)||!observe(current.detail.owner))return;if(current.binding!==entry.before.binding||!sameKbAvailabilityBinding(entry.before.detail,current.detail))throw Error('Different context');if(current.processing||JSON.stringify(current)!==JSON.stringify(reviewed)){update(key,{current,message:'Index readiness or authority changed again, or processing is still pending. Review current state before using it.'});return;}update(key,{phase:'resolved',current,message:'Using current index readiness. The previous request was not repeated and no retrieval was run.',readbackError:null});}
  catch(error){if(!alive||!find(key))return;if(error instanceof KbAvailabilitySessionError){retire();return;}update(key,{current:null,readbackError:'Couldn’t verify reviewed index readiness. Check current state again.'});}
  finally{requests.delete(key);if(alive)update(key,{checking:false});}
 }
 return{entries,retired,observe,blocked,run,check,adopt,retire};
}
export type KbIndexActivity=ReturnType<typeof createKbIndexActivity>;

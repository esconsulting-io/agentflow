import {ref,shallowRef} from 'vue';
import {KbAvailabilitySessionError,KbAvailabilityWriteError,sameKbAvailabilityBinding,type KbAvailabilitySnapshot,type KbAvailabilityRepository} from './kb-availability.ts';
export interface KbAvailabilityEntry{key:string;contextKey:string;targetLabel:string;id:string;name:string;available:boolean;before:KbAvailabilitySnapshot;phase:'pending'|'accepted'|'rejected'|'forbidden'|'conflict'|'uncertain'|'resolved';ack:KbAvailabilitySnapshot|null;current:KbAvailabilitySnapshot|null;checking:boolean;message:string;readbackError:string|null}
export function createKbAvailabilityActivity(){
 const entries=shallowRef<KbAvailabilityEntry[]>([]),retired=ref(false),requests=new Map<string,AbortController>();let alive=true,actor:string|null=null;
 const find=(key:string)=>entries.value.find(entry=>entry.key===key),update=(key:string,patch:Partial<KbAvailabilityEntry>)=>{if(alive)entries.value=entries.value.map(entry=>entry.key===key?{...entry,...patch}:entry);};
 function retire(){if(!alive)return;alive=false;for(const request of requests.values())request.abort();requests.clear();actor=null;entries.value=[];retired.value=true;}
 function observe(owner:string){if(!alive)return false;if(actor!==null&&actor!==owner){retire();return false;}actor=owner;return true;}
 function blocked(contextKey:string,id:string){return!alive||entries.value.some(entry=>entry.contextKey===contextKey&&entry.id===id&&(entry.checking||['pending','uncertain','conflict','forbidden'].includes(entry.phase)||entry.phase==='accepted'&&!entry.current));}
 async function run(contextKey:string,targetLabel:string,repository:KbAvailabilityRepository,before:KbAvailabilitySnapshot,available:boolean){
  if(!observe(before.owner)||blocked(contextKey,before.id)||!before.canChange||before.available===available)return;
  const key=crypto.randomUUID(),request=new AbortController();requests.set(key,request);const entry:KbAvailabilityEntry={key,contextKey,targetLabel,id:before.id,name:before.name,available,before:structuredClone(before),phase:'pending',ack:null,current:null,checking:false,message:'Checking current availability and authority before sending the change…',readbackError:null};entries.value=[...entries.value.filter(item=>item.contextKey!==contextKey||item.id!==before.id),entry];
  try{const result=await repository.change(entry.before,available,request.signal);if(!alive||!find(key)||!observe(result.ack.owner))return;update(key,{phase:'accepted',ack:result.ack,current:result.current,readbackError:result.readbackError,message:result.current?'Availability saved and verified.':'Availability change accepted. The latest saved value needs verification.'});}
  catch(error){if(!alive||!find(key))return;if(error instanceof KbAvailabilitySessionError){retire();return;}const phase=error instanceof KbAvailabilityWriteError?error.kind:'uncertain';update(key,{phase,current:error instanceof KbAvailabilityWriteError?error.current:null,message:phase==='uncertain'?'The availability change may have reached the service. Check current state; the change will not be repeated automatically.':phase==='conflict'?'Knowledge base availability or its metadata changed. Review current state before choosing again.':phase==='forbidden'?'The service denied this availability change. Review current authority and state before choosing again.':'The availability change was rejected. Review current state before an explicit retry.'});}
  finally{requests.delete(key);}
 }
 async function check(key:string,repository:KbAvailabilityRepository,contextKey:string){
  const entry=find(key);if(!alive||!entry||entry.contextKey!==contextKey||entry.checking||entry.phase==='pending')return;const request=new AbortController();requests.set(key,request);update(key,{checking:true,readbackError:null});
  try{const current=await repository.read(entry.id,request.signal);if(!alive||!find(key)||!observe(current.owner))return;if(!sameKbAvailabilityBinding(entry.before,current))throw new KbAvailabilityWriteError('conflict');const known=entry.phase==='accepted'&&entry.ack!==null;
   update(key,{current,...(known&&current.available!==entry.available?{phase:'conflict' as const}:{}),message:known?current.available===entry.available?'Availability saved and verified.':'Current availability differs from the acknowledged change. Review it before choosing again.':'Current availability is shown. It does not establish how the previous attempt finished. Review it before using this state; no change was repeated.'});
  }catch(error){if(!alive||!find(key))return;if(error instanceof KbAvailabilitySessionError){retire();return;}update(key,{current:null,readbackError:'Couldn’t verify current availability. No change was repeated.'});}
  finally{requests.delete(key);if(alive)update(key,{checking:false});}
 }
 async function adopt(key:string,repository:KbAvailabilityRepository,contextKey:string){
  const entry=find(key);if(!alive||!entry?.current||entry.checking||entry.phase==='pending'||entry.contextKey!==contextKey)return;const reviewed=structuredClone(entry.current),request=new AbortController();requests.set(key,request);update(key,{checking:true});
  try{const current=await repository.read(entry.id,request.signal);if(!alive||!find(key)||!observe(current.owner))return;if(!sameKbAvailabilityBinding(entry.before,current))throw new KbAvailabilityWriteError('conflict');if(JSON.stringify(current)!==JSON.stringify(reviewed)){update(key,{current,message:'Availability or authority changed again. Review current state before using it.'});return;}update(key,{phase:'resolved',current,readbackError:null,message:'Using current availability. The previous change was not repeated.'});}
  catch(error){if(!alive||!find(key))return;if(error instanceof KbAvailabilitySessionError){retire();return;}update(key,{current:null,readbackError:'Couldn’t verify the reviewed availability. Check current state again.'});}
  finally{requests.delete(key);if(alive)update(key,{checking:false});}
 }
 return{entries,retired,observe,blocked,run,check,adopt,retire};
}
export type KbAvailabilityActivity=ReturnType<typeof createKbAvailabilityActivity>;

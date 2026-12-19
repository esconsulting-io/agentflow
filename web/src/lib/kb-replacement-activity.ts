import {ref,shallowRef} from 'vue';
import type { KnowledgeBaseSourceResponse as KnowledgeBaseSource } from '@es-agentflow/sdk';
import {KbAvailabilitySessionError,type KbAvailabilitySnapshot} from './kb-availability.ts';
import {KbReplacementWriteError,type KbReplacementReceipt,type KbReplacementRepository,type KbReplacementSnapshot,type KbReplacementVerification} from './kb-replacement.ts';
export interface KbReplacementEntry{key:string;contextKey:string;targetLabel:string;kbId:string;kbName:string;binding:string;before:KbAvailabilitySnapshot;source:KnowledgeBaseSource;fileName:string;sizeBytes:number;phase:'sending'|'accepted'|'uncertain'|'rejected'|'forbidden'|'conflict'|'resolved';receipt:KbReplacementReceipt|null;verification:KbReplacementVerification|null;current:KbReplacementSnapshot|null;checking:boolean;message:string;readbackError:string|null}
export function kbReplacementNeedsReview(entry:KbReplacementEntry){return['uncertain','forbidden','conflict'].includes(entry.phase)||entry.phase==='accepted'&&['unverified','failed','cancelled'].includes(entry.verification?.phase??'');}
export function kbReplacementNeedsDepartureGuard(entry:KbReplacementEntry){return entry.phase==='sending'||entry.phase==='uncertain'||entry.phase==='accepted'&&['pending','unverified'].includes(entry.verification?.phase??'');}
export function createKbReplacementActivity(){
 const entries=shallowRef<KbReplacementEntry[]>([]),retired=ref(false),requests=new Map<string,AbortController>();let alive=true,actor:string|null=null;
 const find=(key:string)=>entries.value.find(entry=>entry.key===key),update=(key:string,patch:Partial<KbReplacementEntry>)=>{if(alive)entries.value=entries.value.map(entry=>entry.key===key?{...entry,...patch}:entry);};
 function retire(){if(!alive)return;alive=false;for(const request of requests.values())request.abort();requests.clear();entries.value=[];actor=null;retired.value=true;}
 function observe(owner:string){if(!alive)return false;if(actor!==null&&actor!==owner){retire();return false;}actor=owner;return true;}
 function blocked(contextKey:string,id:string){return!alive||entries.value.some(entry=>entry.contextKey===contextKey&&entry.kbId===id&&(entry.checking||entry.phase==='sending'||kbReplacementNeedsReview(entry)||entry.phase==='accepted'&&entry.verification?.phase==='pending'));}
 async function run(contextKey:string,targetLabel:string,repository:KbReplacementRepository,before:KbReplacementSnapshot,source:KnowledgeBaseSource,file:File){
  if(!observe(before.detail.owner)||blocked(contextKey,before.detail.id)||!before.canReplace)return;const key=crypto.randomUUID(),request=new AbortController();requests.set(key,request);
  const entry:KbReplacementEntry={key,contextKey,targetLabel,kbId:before.detail.id,kbName:before.detail.name,binding:before.binding,before:structuredClone(before.detail),source:structuredClone(source),fileName:file.name,sizeBytes:file.size,phase:'sending',receipt:null,verification:null,current:null,checking:false,message:'Checking the original file and authority before uploading its replacement…',readbackError:null};entries.value=[...entries.value.filter(item=>item.contextKey!==contextKey||item.kbId!==entry.kbId),entry];
  try{const result=await repository.replace(before,source,file,request.signal);if(!alive||!find(key)||!observe(result.receipt.owner))return;update(key,{phase:'accepted',receipt:result.receipt,verification:result.verification,message:result.verification.message,readbackError:result.readbackError});}
  catch(error){if(!alive||!find(key))return;if(error instanceof KbAvailabilitySessionError){retire();return;}const phase=error instanceof KbReplacementWriteError?error.kind:'uncertain',current=error instanceof KbReplacementWriteError?error.current:null;if(current&&!observe(current.detail.owner))return;update(key,{phase,current,message:phase==='uncertain'?'The replacement may have reached the service. Check current sources; this upload will not be repeated automatically.':phase==='conflict'?'The original file or knowledge base changed. Review current sources before choosing again.':phase==='forbidden'?'Current authority or source eligibility does not allow this replacement. Review current sources before choosing again.':'The replacement was rejected. Review current sources before an explicit new attempt.'});}
  finally{requests.delete(key);}
 }
 async function check(key:string,repository:KbReplacementRepository,contextKey:string){
  const entry=find(key);if(!alive||!entry||entry.contextKey!==contextKey||entry.phase==='sending'||entry.checking)return;const request=new AbortController();requests.set(key,request);update(key,{checking:true,readbackError:null});
  try{if(entry.receipt){const verification=await repository.check(entry.receipt,request.signal);if(alive&&find(key))update(key,{verification,message:verification.message});}
   if(!entry.receipt||kbReplacementNeedsReview(find(key)??entry)){const current=await repository.read(entry.kbId,request.signal);if(!alive||!find(key)||!observe(current.detail.owner))return;if(current.binding!==entry.binding)throw Error('Different context');update(key,{current,...(!entry.receipt?{message:'Current sources are shown. They do not establish how the previous upload finished. Review them before using this state; no upload was repeated.'}:{})});}
  }catch(error){if(!alive||!find(key))return;if(error instanceof KbAvailabilitySessionError){retire();return;}update(key,{current:null,readbackError:'Couldn’t verify the replacement and current sources. No upload was repeated.'});}
  finally{requests.delete(key);if(alive)update(key,{checking:false});}
 }
 async function adopt(key:string,repository:KbReplacementRepository,contextKey:string){
  const entry=find(key);if(!alive||!entry?.current||entry.contextKey!==contextKey||entry.checking||!kbReplacementNeedsReview(entry))return;const reviewed=structuredClone(entry.current),request=new AbortController();requests.set(key,request);update(key,{checking:true,readbackError:null});
  try{const current=await repository.read(entry.kbId,request.signal);if(!alive||!find(key)||!observe(current.detail.owner))return;if(current.binding!==entry.binding)throw Error('Different context');if(JSON.stringify(current)!==JSON.stringify(reviewed)){update(key,{current,message:'Sources or authority changed again. Review current state before using it.'});return;}update(key,{phase:'resolved',current:null,message:'Using current sources. The previous upload was not repeated.',readbackError:null});}
  catch(error){if(!alive||!find(key))return;if(error instanceof KbAvailabilitySessionError){retire();return;}update(key,{current:null,readbackError:'Couldn’t verify the reviewed sources. Check current state again.'});}
  finally{requests.delete(key);if(alive)update(key,{checking:false});}
 }
 return{entries,retired,observe,blocked,run,check,adopt,retire};
}
export type KbReplacementActivity=ReturnType<typeof createKbReplacementActivity>;

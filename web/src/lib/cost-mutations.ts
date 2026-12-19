import {ref,shallowRef} from 'vue';
export type CostMutationPhase='idle'|'writing'|'confirming'|'confirmed'|'rejected'|'conflict'|'unknown'|'reconciled';
export class CostMutationError extends Error {
 readonly outcome:'rejected'|'conflict'|'unknown';
 constructor(outcome:'rejected'|'conflict'|'unknown',message:string){super(message);this.outcome=outcome;this.name='CostMutationError';}
}
export function createCostMutation<T>(){
 const phase=ref<CostMutationPhase>('idle'),error=ref<string|null>(null),result=shallowRef<T|null>(null),acknowledged=ref(false);
 let generation=0,controller:AbortController|null=null,confirmation:((signal:AbortSignal)=>Promise<T>)|null=null;
 const busy=()=>phase.value==='writing'||phase.value==='confirming';
 function abort(){generation++;controller?.abort();controller=null;}
 function reset(){abort();phase.value='idle';error.value=null;result.value=null;acknowledged.value=false;confirmation=null;}
 async function confirm(read:(signal:AbortSignal)=>Promise<T>,next:'confirmed'|'reconciled'){
  const current=++generation,task=controller=new AbortController();phase.value='confirming';error.value=null;
  try{const data=await read(task.signal);if(current!==generation||task.signal.aborted)return null;result.value=data;phase.value=next;return data;}
  catch(reason){if(current!==generation||task.signal.aborted)return null;phase.value='unknown';error.value=reason instanceof Error?reason.message:'Readback failed.';return null;}
  finally{if(current===generation)controller=null;}
 }
 async function run(write:(signal:AbortSignal)=>Promise<void>,read:(signal:AbortSignal)=>Promise<T>){
  if(busy()||phase.value==='unknown'||phase.value==='conflict')return null;
  abort();const current=++generation,task=controller=new AbortController();confirmation=read;phase.value='writing';error.value=null;result.value=null;acknowledged.value=false;
  try{await write(task.signal);if(current!==generation||task.signal.aborted)return null;acknowledged.value=true;return await confirm(read,'confirmed');}
  catch(reason){if(current!==generation||task.signal.aborted)return null;phase.value=reason instanceof CostMutationError?reason.outcome:'unknown';error.value=reason instanceof Error?reason.message:'Write outcome unknown.';return null;}
  finally{if(current===generation)controller=null;}
 }
 async function check(){if(phase.value!=='unknown'||!confirmation)return null;return confirm(confirmation,'confirmed');}
 async function reconcile(read:(signal:AbortSignal)=>Promise<T>){if(busy()||phase.value!=='conflict')return null;confirmation=read;return confirm(read,'reconciled');}
 return {phase,error,result,acknowledged,run,check,reconcile,abort,reset};
}
export type CostMutation<T>=ReturnType<typeof createCostMutation<T>>;

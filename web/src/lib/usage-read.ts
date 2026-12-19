import { retryRead } from './read-recovery.ts';
import{ref,shallowRef}from'vue';
export function createUsageRead<T>(){
 const data=shallowRef<T|null>(null),status=ref<'idle'|'loading'|'ready'|'error'>('idle'),error=ref<string|null>(null);let generation=0,controller:AbortController|null=null;
 function abort(){generation++;controller?.abort();controller=null;}
 async function load(read:(signal:AbortSignal)=>Promise<T>,options:{retainData?:boolean}={}){abort();const current=generation,task=controller=new AbortController();status.value='loading';if(!options.retainData)data.value=null;error.value=null;
  try{const result=await retryRead(read,task.signal);if(current===generation&&!task.signal.aborted){data.value=result;status.value='ready';}}
  catch(reason){if(current===generation&&!task.signal.aborted){error.value=reason instanceof Error?reason.message:'Usage is unavailable.';status.value='error';}}
  finally{if(current===generation)controller=null;}
 }
 function clear(){abort();data.value=null;error.value=null;status.value='idle';}
 function accept(value:T){abort();data.value=value;error.value=null;status.value='ready';}
 function fail(message:string){clear();error.value=message;status.value='error';}
 return{data,status,error,load,abort,clear,accept,fail};
}

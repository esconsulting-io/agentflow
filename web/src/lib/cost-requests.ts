import { retryRead } from './read-recovery.ts';
import {ref,shallowRef} from 'vue';
export type CostReadStatus='idle'|'loading'|'ready'|'error'|'unavailable';
export function createCostRead<T>(){
 const status=ref<CostReadStatus>('idle'),data=shallowRef<T|null>(null),error=ref<string|null>(null);
 let controller:AbortController|null=null,generation=0;
 function abort(){generation++;controller?.abort();controller=null;}
 function unavailable(){abort();data.value=null;error.value=null;status.value='unavailable';}
 function accept(value:T){abort();data.value=value;error.value=null;status.value='ready';}
 async function load(read:(signal:AbortSignal)=>Promise<T>,options:{retainData?:boolean}={}){
  abort();const current=++generation,task=controller=new AbortController();status.value='loading';if(!options.retainData)data.value=null;error.value=null;
  try{const value=await retryRead(signal => read(signal), task.signal);if(current!==generation||task.signal.aborted)return;data.value=value;status.value='ready';}
  catch(reason){if(current!==generation||task.signal.aborted)return;data.value=null;error.value=reason instanceof Error?reason.message:'This Cost resource could not load.';status.value='error';}
  finally{if(current===generation)controller=null;}
 }
 return {status,data,error,load,abort,unavailable,accept};
}

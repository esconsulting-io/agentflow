import type{UsageHost,UsageMetrics,UsageRange}from'./usage';
export function createUsageCache(ownerKey:string,clock:()=>number=Date.now){
 let owner=ownerKey,allowed=false,scoped=false,revision=0;const entries=new Map<UsageRange,{at:number;value:UsageMetrics}>();
 type Flight={controller:AbortController;consumers:Set<symbol>;promise:Promise<UsageMetrics>;settled:boolean};const pending=new Map<UsageRange,Flight>();
 function clear(){revision++;entries.clear();for(const flight of pending.values())flight.controller.abort();pending.clear();}
 function accept(host:UsageHost){const next=host.identityKey??ownerKey,nextAllowed=host.enabled&&host.state==='ready'&&host.canManageTenant===true&&host.metricsAvailable!==false;if(owner!==next||!nextAllowed)clear();owner=next;allowed=nextAllowed;scoped=host.presentation==='scoped';}
 function fresh(range:UsageRange){const entry=entries.get(range),age=entry?clock()-entry.at:Infinity;return allowed&&age>=0&&age<60000;}
 async function read(range:UsageRange,signal:AbortSignal,fetcher:(signal:AbortSignal)=>Promise<UsageMetrics>,force=false){
  signal.throwIfAborted();if(!allowed)throw new Error('Verify Usage access before loading metrics.');if(scoped&&!force&&fresh(range))return structuredClone(entries.get(range)!.value);
  let flight=scoped?pending.get(range):undefined;
  if(!flight||flight.controller.signal.aborted){const version=revision,controller=new AbortController();flight={controller,consumers:new Set(),settled:false,promise:null!};const current=flight;
   flight.promise=Promise.resolve().then(()=>fetcher(controller.signal)).then(value=>{controller.signal.throwIfAborted();if(version!==revision||!allowed)throw new Error('The Usage owner changed before the read completed.');entries.set(range,{at:clock(),value:structuredClone(value)});return value;}).finally(()=>{current.settled=true;if(pending.get(range)===current)pending.delete(range);});if(scoped)pending.set(range,flight);
  }
  const current=flight,consumer=Symbol();current.consumers.add(consumer);
  return new Promise<UsageMetrics>((resolve,reject)=>{function cleanup(){signal.removeEventListener('abort',aborted);current.consumers.delete(consumer);if(!current.settled&&!current.consumers.size)current.controller.abort();}function aborted(){cleanup();reject(signal.reason??new DOMException('Aborted','AbortError'));}signal.addEventListener('abort',aborted,{once:true});current.promise.then(value=>{cleanup();if(signal.aborted)reject(signal.reason);else resolve(structuredClone(value));},reason=>{cleanup();reject(reason);});});
 }
 return{accept,fresh,read,clear};
}

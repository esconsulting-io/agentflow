import{createUsageCache}from'./usage-lifecycle';
import{usageTools}from'./usage-tables';
import type{WorkspaceContext}from'./workspace-scope';
import{contextUrl}from'./workspace-scope';
import{parseUsageComparison,parseUsageHost,parseUsageMetrics,type UsageRange,type UsageRepository}from'./usage';
export function createDemoUsageRepository(context:WorkspaceContext,fetcher:typeof fetch=fetch):UsageRepository{
 const key=JSON.stringify(['preview',context.provider.provider_id,context.path?.path??[]]),cache=createUsageCache(key);let currentHost:import('./usage').UsageHost|null=null;
 async function read(view:'host'|'metrics'|'tools',signal:AbortSignal,range?:UsageRange){
  const url=new URL(contextUrl(new URL('/demo/usage/metrics.json','https://preview.invalid'),context),'https://preview.invalid');url.searchParams.set('view',view);url.searchParams.set('path',JSON.stringify(context.path?.path??[]));if(range)url.searchParams.set('range',range);if(view==='tools')url.searchParams.set('include_unavailable',String(currentHost?.presentation==='package'));
  const response=await fetcher(url.pathname+url.search,{signal,cache:'no-store',headers:{Accept:'application/json'}});if(!response.ok)throw new Error('Usage data could not load.');const payload=await response.json();signal.throwIfAborted();return view==='host'?payload.host:view==='tools'?payload.tools??[]:payload.metrics?.[range!];
 }
 return{mode:'demo',key,isFresh:cache.fresh,tools:async signal=>usageTools(await read('tools',signal)),host:async signal=>{const host=parseUsageHost(await read('host',signal));currentHost=host;cache.accept(host);return host;},metrics:(range,signal,options)=>cache.read(range,signal,async shared=>parseUsageMetrics(await read('metrics',shared,range),range),options?.force),
  async comparison(window,signal){
   const response=await fetcher('/demo/usage/comparisons.json',{signal});
   if(!response.ok)throw new Error('Usage comparisons could not load.');
   const payload=await response.json();
   signal.throwIfAborted();
   const comparison=payload[window.range];
   return comparison?.since===window.since?parseUsageComparison(comparison,window):null;
  },
 };
}

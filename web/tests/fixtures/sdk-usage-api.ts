import {toolWire} from './sdk3-contract.ts';
import{sdkCostApi}from'./sdk-cost-api.ts';
import{usageFixture}from'../browser/fixtures/usage.ts';
import type{CostFixtureBase}from'./cost-api';
export function sdkUsageApi(base:CostFixtureBase='P'){
 const core=sdkCostApi(base),records=usageFixture(),other=structuredClone(records),calls:Array<{path:string;method:string;url:URL;headers:Headers;signal?:AbortSignal|null}>=[],failures=new Map<string,number>();other.metrics['30d'].totals.requests=77;
 let before=async(_path:string)=>{};
 const fetcher:typeof fetch=async(input,init)=>{
  const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url),path=url.pathname.slice(url.pathname.indexOf('/api/v1/')),method=init?.method??'GET',headers=new Headers(init?.headers);
  calls.push({path,method,url,headers,signal:init?.signal});
  if(path!=='/api/v1/admin/usage/metrics'&&path!=='/api/v1/tools')return core.fetcher(input,init);
  const token=headers.get('authorization')?.replace(/^Bearer /,''),identity=structuredClone(core.identities.get(token??'')??null),tenant=headers.get('x-agentflow-tenant');
  if(!identity)return Response.json({detail:'Synthetic authentication required'},{status:401});
  if(!identity.admin||tenant&&tenant!==identity.tenantId&&!identity.tenantGrants?.includes(tenant))return Response.json({detail:'Synthetic admin required'},{status:403});
  const owner=tenant??identity.tenantId,selected=owner==='cost-tenant-b'?other:records,range=url.searchParams.get('range')??'30d',status=failures.get(path)??200;
  const value=structuredClone(path.endsWith('/metrics')?(selected.metrics as Record<string,unknown>)[range]:selected.tools.map((tool,index)=>toolWire({...tool,id:'usage-tool-'+index,description:'Synthetic Usage metadata',parameters:{type:'object',properties:{}}})));
  await before(path);init?.signal?.throwIfAborted();
  return Response.json(status===200?value:{detail:'Synthetic Usage failure'},{status});
 };
 return{...core,records,other,calls,failures,fetcher,setBefore(next:typeof before){before=next;}};
}

import type { Page } from '@playwright/test';
import { installTools } from './tools-fixture';

export type Snapshot = { id:string; name:string; revision:number; description:string; group:string|null; tags:string[]; enabled:boolean; requiresApproval:boolean; source:'custom'|'system'; agentId:string|null };
export type Operation = 'retrieve'|'update'|'approval'|'availability';
export type Call = {operation:Operation;agentId?:string;toolId:string;patch?:Record<string,unknown>;enabled?:boolean;timeout?:number};
export function deferred(){let resolve!:()=>void;const promise=new Promise<void>(r=>resolve=r);return {promise,resolve};}
export async function installSettings(page:Page,existing?:Awaited<ReturnType<typeof installTools>>){
 const api=existing??await installTools(page);
 Object.assign(api.host,{operationsUrl:'/demo/tools/manage.json'});
 api.catalogs.tools=api.catalogs.tools.map(row=>({...row,toolInfo:{source:row.id==='t-01'?'system':'custom',agentId:row.id==='t-01'?null:'agent-main',revision:7,name:row.id==='t-06'?'fetch_customer':row.id==='t-01'?'search_knowledge':'other_tool'}}));
 const records=new Map<string,Snapshot>([
  ['t-06',{id:'t-06',name:'fetch_customer',revision:8,description:'Authoritative description',group:'Current group',tags:['current'],enabled:true,requiresApproval:false,source:'custom',agentId:'agent-main'}],
  ['t-01',{id:'t-01',name:'search_knowledge',revision:3,description:'System description',group:'System',tags:[],enabled:true,requiresApproval:false,source:'system',agentId:null}],
 ]);
 const service={api,records,calls:[] as Call[],rejections:[] as {operation:Operation;toolId:string;status:number}[],failures:new Map<Operation,{status:number;message:string}>(),disconnectBefore:false,unverifiedAfterCommit:null as 'invalid-response'|'disconnect'|null,beforeOperation:async(_call:Call)=>{},
  inspect(id='t-06'){return structuredClone(records.get(id)!);},
  sync(){api.catalogs.tools=api.catalogs.tools.map(row=>{const item=records.get(row.id);return item?{...row,description:item.description,group:item.group??'',enabled:item.enabled?'Enabled':'Disabled',toolInfo:{...row.toolInfo,source:item.source,agentId:item.agentId,revision:item.revision,name:item.name}}:row;});}
 };
 await page.route('**/demo/tools/manage.json*',async route=>{
  const request=route.request(),url=new URL(request.url());
  if(request.method()==='GET'&&url.searchParams.get('operation')==='list-toolkits'){await route.fulfill({json:[]});return;}
  const call=(request.method()==='GET'?{operation:'retrieve',agentId:url.searchParams.get('agentId')??undefined,toolId:url.searchParams.get('toolId')??''}:request.postDataJSON()) as Call;
  service.calls.push(structuredClone(call));
  const failure=service.failures.get(call.operation);let snapshot=service.inspect(call.toolId);
  await service.beforeOperation(call);if(call.operation!=='retrieve')snapshot=service.inspect(call.toolId);
  if(call.operation!=='retrieve'&&service.disconnectBefore){service.disconnectBefore=false;await route.abort('failed');return;}
  if(failure){await route.fulfill({status:failure.status,json:{message:failure.message}});return;}
  if(!snapshot){await route.fulfill({status:404,json:{message:'Tool unavailable'}});return;}
  if(call.operation==='update'){
   if(call.patch?.expected_revision!==snapshot.revision){service.rejections.push({operation:call.operation,toolId:call.toolId,status:409});await route.fulfill({status:409,json:{message:'Revision conflict'}});return;}
   const allowed=['expected_revision','description','group','tags'];
   if(Object.keys(call.patch??{}).some(key=>!allowed.includes(key))){await route.fulfill({status:422,json:{message:'Unsupported metadata field'}});return;}
   for(const key of ['description','group','tags'] as const)if(Object.hasOwn(call.patch??{},key))(snapshot as Record<string,unknown>)[key]=key==='description'?call.patch![key]??'':structuredClone(call.patch![key]);
   snapshot.revision++;
  }else if(call.operation==='approval')snapshot.requiresApproval=call.enabled===true;
  else if(call.operation==='availability')snapshot.enabled=call.enabled===true;
  if(call.operation!=='retrieve'){records.set(snapshot.id,structuredClone(snapshot));service.sync();}
  if(call.operation==='update'&&service.unverifiedAfterCommit){if(service.unverifiedAfterCommit==='disconnect')await route.abort('failed');else await route.fulfill({json:{accepted:true}});return;}
  await route.fulfill({json:structuredClone(snapshot)});
 });
 return service;
}
export const panel=(page:Page)=>page.locator('#tool-details-panel');
export async function openTool(page:Page,name='Fetch customer'){
 await page.goto('/configuration/tools');await page.getByRole('button',{name:`View ${name}`,exact:true}).click();
}
export async function edit(page:Page){
 const button=panel(page).getByRole('button',{name:'Edit tool',exact:true});
 await button.waitFor({state:'visible'});await button.click();
}

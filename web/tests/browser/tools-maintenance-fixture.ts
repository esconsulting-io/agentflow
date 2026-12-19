import type {Page} from '@playwright/test';
import type {CatalogRow} from '../../src/lib/tools-catalog.ts';
import {installTools} from './tools-fixture';
import {deferred} from './tools-settings-fixture';
export {deferred};
export const archivedSource=`/**
 * @tool
 * @name fetch_customer
 * @description Find one customer.
 * @group Customer data
 */
export function lookup(customer_id) { return {customer_id}; }

/**
 * @tool
 * @name create_ticket
 * @description Open one support ticket.
 * @group Customer data
 */
export async function create_ticket(subject) { return {subject}; }
`;
export type MaintenanceCall={operation:string;module_name?:string;agent_id?:string;agentId?:string;toolId?:string;source?:string;filename?:string;patch?:Record<string,unknown>;enabled?:boolean};
type RecordValue={id:string;name:string;source:string;agentId:string|null;agents:{id:string;name:string}[];revision:number;description:string;group:string|null;tags:string[];enabled:boolean;requiresApproval:boolean};
const copy=<T>(value:T):T=>structuredClone(value);
function preview(source:string){return [...source.matchAll(/\/\*\*([\s\S]*?)\*\/\s*export\s+(?:async\s+)?function\s+(\w+)\s*\(/g)].map(match=>{const tag=(key:string)=>match[1]!.match(new RegExp('@'+key+'\\s+([^\\r\\n*]+)'))?.[1]?.trim();return{export_name:match[2]!,name:tag('name')??match[2]!,description:tag('description')??'',group:tag('group')??'Custom Tools',args_schema:{type:'object',properties:{}},integration_dependencies:[],network_allowlist:[],tags:[]};});}
export async function installMaintenance(page:Page){
 const api=await installTools(page);api.host.operationsUrl='/demo/tools/manage.json';
 const agents=[{id:'agent-a',name:'Sales'},{id:'agent-b',name:'Support'},{id:'agent-a',name:'Sales'},{id:'agent-main',name:'Main'}];
 const records=new Map<string,RecordValue>([['t-06',{id:'t-06',name:'fetch_customer',source:'toolkit',agentId:'agent-main',agents,revision:8,description:'Find one customer.',group:'Customer data',tags:['customer'],enabled:true,requiresApproval:false}],['t-01',{id:'t-01',name:'search_knowledge',source:'system',agentId:null,agents:[],revision:3,description:'System description',group:'System',tags:[],enabled:true,requiresApproval:false}]]);
 let moduleOwner=true;
 const service={api,records,calls:[] as MaintenanceCall[],source:archivedSource,moduleName:'customer_tools',recordAgentIdFromImport:false,get owner(){return moduleOwner;},set owner(value:boolean){moduleOwner=value;for(const item of records.values())if(item.source!=='system')item.source=value?'toolkit':'custom';service.sync();},failures:new Map<string,{status:number;message:string}>(),disconnectAfter:new Set<string>(),before:async(_call:MaintenanceCall)=>{},assignments:new Map([['t-06',new Set(['agent-a','agent-b','agent-main'])],['ticket-id',new Set(['agent-main'])]]),
  sync(){api.catalogs.tools=api.catalogs.tools.filter(row=>row.id!=='t-06'||records.has('t-06')).map(row=>{const item=records.get(row.id);return item?{...row,name:item.source==='system'?row.name:item.name==='fetch_customer'?'Fetch customer':item.name.replaceAll('_',' ').replace(/\b\w/g,c=>c.toUpperCase()),description:item.description,group:item.group??'',enabled:item.enabled?'Enabled':'Disabled',toolInfo:copy({source:item.source,agentId:item.agentId,name:item.name,revision:item.revision,agents:item.agents})} as CatalogRow:row;});for(const item of records.values()){if(!api.catalogs.tools.some(row=>row.id===item.id))api.catalogs.tools.push({id:item.id,name:item.name.replaceAll('_',' ').replace(/\b\w/g,c=>c.toUpperCase()),description:item.description,group:item.group??'',enabled:item.enabled?'Enabled':'Disabled',toolInfo:copy({source:item.source,agentId:item.agentId,name:item.name,revision:item.revision,agents:item.agents})} as any);}},
  snapshot(){return{source:service.source,records:copy([...records.values()]),assignments:[...service.assignments].map(([id,ids])=>({id,agents:[...ids]}))};}
 };
 service.sync();
 await page.route('**/demo/tools/manage.json*',async route=>{
  const request=route.request(),url=new URL(request.url());const call=(request.method()==='GET'?{operation:url.searchParams.get('operation')??'retrieve',module_name:url.searchParams.get('module_name')??undefined,agentId:url.searchParams.get('agentId')??undefined,toolId:url.searchParams.get('toolId')??undefined}:request.postDataJSON()) as MaintenanceCall;
  service.calls.push(copy(call));const failure=service.failures.get(call.operation+(call.agent_id?':'+call.agent_id:call.agentId?':'+call.agentId:''))??service.failures.get(call.operation);await service.before(call);
  if(failure){await route.fulfill({status:failure.status,json:{message:failure.message}});return;}
  const tools=preview(service.source),toolId=(name:string)=>name==='fetch_customer'?'t-06':name==='create_ticket'?'ticket-id':'renamed-lookup';
  if(call.operation==='list-toolkits'){await route.fulfill({json:service.owner?[{module_name:service.moduleName,sha256:'a'.repeat(64),s3_key:'fixture/'+service.moduleName,tools:tools.map(tool=>({name:tool.name,id:toolId(tool.name),export_name:tool.export_name,revision:records.get(toolId(tool.name))?.revision??1}))}]:[]});return;}
  if(call.operation==='export-toolkit'){await route.fulfill({json:{module_name:service.moduleName,sha256:'a'.repeat(64),source:service.source,tools}});return;}
  if(call.operation==='validate-toolkit'){await route.fulfill({json:{valid:true,module_name:call.module_name,sha256:'b'.repeat(64),tools:preview(call.source!)}});return;}
  if(call.operation==='import-toolkit'){
   const discovered=preview(call.source!),result=[];service.source=call.source!;
   for(const tool of discovered){const id=toolId(tool.name),previous=records.get(id);const ids=service.assignments.get(id)??new Set<string>();ids.add(call.agent_id!);service.assignments.set(id,ids);const item={id,name:tool.name,source:'toolkit',agentId:service.recordAgentIdFromImport?call.agent_id!:'agent-main',agents:[...ids].map(id=>({id,name:id})),revision:(previous?.revision??0)+1,description:tool.description,group:tool.group,tags:[],enabled:true,requiresApproval:false};records.set(id,item);result.push({name:tool.name,tool_id:id,status:previous?'updated':'created',revision:item.revision,export_name:tool.export_name});}
   for(const id of ['t-06','ticket-id'])if(!discovered.some(tool=>toolId(tool.name)===id)){records.delete(id);service.assignments.delete(id);api.catalogs.tools=api.catalogs.tools.filter(row=>row.id!==id);}
   service.sync();if(service.disconnectAfter.delete('import-toolkit:'+call.agent_id)){await route.abort('failed');return;}await route.fulfill({json:{module_name:call.module_name,sha256:'b'.repeat(64),s3_key:'fixture/'+call.module_name,tools:result}});return;
  }
  if(call.operation==='uninstall-toolkit'){const removed:string[]=tools.map(tool=>toolId(tool.name));service.owner=false;service.source='';for(const id of removed){records.delete(id);service.assignments.delete(id);}api.catalogs.tools=api.catalogs.tools.filter(row=>!removed.includes(row.id));await route.fulfill({json:{module_name:service.moduleName,removed_tools:removed}});return;}
  if(call.operation==='delete-agent-tool'){service.assignments.get(call.toolId!)?.delete(call.agentId!);const item=records.get(call.toolId!);if(item)item.agents=item.agents.filter(agent=>agent.id!==call.agentId);service.sync();if(service.disconnectAfter.delete('delete-agent-tool:'+call.agentId)){await route.abort('failed');return;}await route.fulfill({status:204});return;}
  if(call.operation==='delete-catalog-tool'){records.delete(call.toolId!);service.assignments.delete(call.toolId!);api.catalogs.tools=api.catalogs.tools.filter(row=>row.id!==call.toolId);await route.fulfill({status:204});return;}
  const item=records.get(call.toolId!);if(!item){await route.fulfill({status:404,json:{message:'Tool unavailable'}});return;}
  if(call.operation==='update'){if(call.patch?.expected_revision!==item.revision){await route.fulfill({status:409,json:{message:'Revision conflict'}});return;}for(const key of ['description','group','tags'] as const)if(Object.hasOwn(call.patch??{},key))(item as any)[key]=copy(call.patch![key]);item.revision++;}
  if(call.operation==='approval')item.requiresApproval=call.enabled===true;if(call.operation==='availability')item.enabled=call.enabled===true;service.sync();await route.fulfill({json:copy(item)});
 });return service;
}
export const details=(page:Page)=>page.locator('#tool-details-panel');
export async function enterMaintenance(page:Page){await page.goto('/configuration/tools');await page.getByRole('button',{name:'View Fetch customer',exact:true}).click();return details(page);}

import type {Page} from '@playwright/test';
import {installSkillSave} from './sp06';
export const skillsDemoPath=[{provider:'demo',scope_type:'product',scope_id:'atlas'},{provider:'demo',scope_type:'department',scope_id:'customer-success'}];
export function skillBinding(id:string,enabled:boolean,level=1){return{id:null,...skillsDemoPath[level]!,resource_type:'skill',resource_id:id,binding_action:enabled?'add':'remove',binding_document:{enabled},inheritance_policy:'inherit',included_external_scope_ids:[],excluded_external_scope_ids:[],created_at:null,updated_at:null};}
export async function installSkillAvailability(page:Page){
 const api=Object.assign(await installSkillSave(page),{bindings:[] as ReturnType<typeof skillBinding>[],availabilityWrites:[] as {view:string;url:URL;body:Record<string,unknown>}[],policyReads:[] as URL[],agentResourceReads:0,rejectAvailability:0,failConfirmation:0,acceptedAvailability:0,beforeAvailability:async()=>{}});
 await page.route('**/demo/agents.json*',async route=>{
  const url=new URL(route.request().url());if(url.searchParams.get('part')!=='resources'){await route.continue();return;}
  api.agentResourceReads++;const response=await route.fetch(),raw=await response.json();
  raw.resources['10000000-0000-4000-8000-000000000002'].skills=api.records.map(record=>{
   let available=record.available;for(const binding of api.bindings)if(binding.resource_id===record.id||binding.resource_id===record.name)available=binding.binding_document.enabled;
   return{id:record.id,name:record.name,description:record.description,assigned:record.id==='skill-A',available};
  });await route.fulfill({json:raw});
 });
 await page.route('**/demo/catalogs/skills.json*',async route=>{
  const url=new URL(route.request().url()),view=url.searchParams.get('view');
  if(view==='effective'){
   api.policyReads.push(url);
   if(api.acceptedAvailability&&api.failConfirmation>0){api.failConfirmation--;await route.fulfill({status:503,body:'Confirmation policy unavailable'});return;}
   const type=url.searchParams.get('scopeType'),id=url.searchParams.get('scopeId')??'';
   const path=type==='tenant'?[]:type==='product'?[{provider:'demo',scope_type:'product',scope_id:id}]:type==='department'?[{provider:'demo',scope_type:'product',scope_id:id==='research'?'boreal':'atlas'},{provider:'demo',scope_type:'department',scope_id:id}]:skillsDemoPath;
   const bindings=api.bindings.filter(binding=>path.some(ref=>ref.provider===binding.provider&&ref.scope_type===binding.scope_type&&ref.scope_id===binding.scope_id));
   await route.fulfill({json:{provider_id:'demo',path,config:{},sources:[],resource_bindings:structuredClone(bindings),resource_decisions:[],tool_decisions:[]}});return;
  }
  if(view==='detail'&&api.acceptedAvailability&&api.failConfirmation>0){api.failConfirmation--;await route.fulfill({status:503,body:'Confirmation detail unavailable'});return;}
  if(view!=='set-enabled'&&view!=='upsert-binding'){await route.fallback();return;}
  const body=route.request().postDataJSON() as Record<string,unknown>;api.availabilityWrites.push({view,url,body:structuredClone(body)});await api.beforeAvailability();
  if(api.rejectAvailability>0){api.rejectAvailability--;await route.fulfill({status:422,body:'Rejected availability'});return;}
  if(view==='set-enabled'){
   const id=String(body.id);const row=api.records.find(row=>row.id===id),detail=api.details.get(id);if(!row||!detail){await route.fulfill({status:404,body:'Missing skill'});return;}
   row.available=body.enabled===true;detail.available=row.available;
  }else api.bindings.push({...skillBinding(String(body.resource_id),body.binding_document!==null&&(body.binding_document as Record<string,unknown>).enabled===true),provider:String(body.provider),scope_type:String(body.scope_type),scope_id:String(body.scope_id)});
  api.acceptedAvailability++;await route.fulfill({json:{accepted:true}});
 });
 return api;
}

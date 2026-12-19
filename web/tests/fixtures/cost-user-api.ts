import {costCapApi} from './cost-cap-api.ts';
import type {CostFixtureBase} from './cost-api.ts';
export function costUserApi(base:CostFixtureBase='P'){
 const api=costCapApi(base),previousFetch=api.fetch.bind(api);
 const users=new Map(api.records.summary.by_user.filter(row=>row.user_id).map(row=>[row.user_id!,{user_id:row.user_id!,monthly_budget_usd:row.monthly_budget_usd,monthly_budget_usd_exact:row.monthly_budget_usd===null?null:String(row.monthly_budget_usd),effective_monthly_budget_usd:row.effective_monthly_budget_usd,user_cap_usd:row.effective_monthly_budget_usd,user_cap_usd_exact:String(row.effective_monthly_budget_usd),tenant_cap_usd:40,tenant_cap_usd_exact:'40',current_spend_usd:row.monthly_spend_usd,remaining_usd:row.monthly_remaining_usd,percent_used:row.monthly_percent_used,period_resets_at:'2026-05-01T00:00:00.000Z',can_update:row.budget_editable}]));
 const userWrites:Array<{user_id:string;user_cap_usd:number|null}>=[],userControl={loseResponse:false,dropBeforeWrite:false,failConfirmation:false,failSummary:false,normalizedCap:null as number|null};
 function snapshot(view:string,url:URL){
  const id=url.searchParams.get('userId')??'';return view==='userBudget'?structuredClone(users.get(id)):null;
 }
 async function fetch(url:URL,method='GET',body:unknown=null){
  const view=url.pathname.split('/').at(-1)??'';
  if(view!=='userBudget'&&view!=='userCap')return previousFetch(url,method,body);
  api.calls.push({view,method,url:new URL(url),body:structuredClone(body)});
  if(method==='GET'){
   const data=snapshot(view,url),failure=api.failures.get(view);await api.beforeRead(view,url);
   return failure?{status:failure,json:{message:'Saved user cap unavailable.'}}:data?{status:200,json:data}:{status:404,json:{message:'User budget not found.'}};
  }
  const value=body as {user_id:string;user_cap_usd:number|null},user=users.get(value.user_id);
  if(!user||!user.can_update)return {status:403,json:{message:'User cap update rejected.',outcome:'rejected'}};
  if(value.user_cap_usd!==null&&(!Number.isFinite(value.user_cap_usd)||value.user_cap_usd<.01))return{status:422,json:{message:'Invalid user cap.',outcome:'rejected'}};
  const failure=api.failures.get(view);await api.beforeWrite(view,body);
  if(failure)return {status:failure,json:{message:'User cap update rejected.',outcome:'rejected'}};
  if(userControl.dropBeforeWrite){userControl.dropBeforeWrite=false;return{status:200,json:{},loseResponse:true};}
  userWrites.push(structuredClone(value));const accepted=userControl.normalizedCap??value.user_cap_usd,effective=accepted??20;
  Object.assign(user,{monthly_budget_usd:accepted,monthly_budget_usd_exact:accepted===null?null:String(accepted),effective_monthly_budget_usd:effective,user_cap_usd:effective,user_cap_usd_exact:String(effective),remaining_usd:effective-user.current_spend_usd,percent_used:user.current_spend_usd/effective*100});
  const row=api.records.summary.by_user.find(row=>row.user_id===value.user_id)!;
  Object.assign(row,{monthly_budget_usd:accepted,monthly_budget_usd_exact:accepted===null?null:String(accepted),effective_monthly_budget_usd:effective,user_cap_usd:effective,user_cap_usd_exact:String(effective),monthly_remaining_usd:user.remaining_usd,user_cap_remaining_usd:user.remaining_usd,user_cap_remaining_usd_exact:String(user.remaining_usd),monthly_percent_used:user.percent_used,user_cap_percent_used:user.percent_used});
  const diagnostic=api.records.enforcement.principals.find(row=>row.principal_id===value.user_id);if(diagnostic)Object.assign(diagnostic,{cap_usd:effective,cap_usd_exact:String(effective)});
  if(userControl.failConfirmation)api.failures.set('userBudget',503);if(userControl.failSummary)api.failures.set('summary',503);
  const lost=userControl.loseResponse;userControl.loseResponse=false;return {status:200,json:structuredClone(user),loseResponse:lost};
 }
 return Object.assign(api,{fetch,users,userWrites,userControl});
}

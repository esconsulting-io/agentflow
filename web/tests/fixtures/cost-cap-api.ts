import {costApi,type CostFixtureBase} from './cost-api.ts';
export function costCapApi(base:CostFixtureBase='P'){
 const api=costApi(base),readFetch=api.fetch.bind(api);
 Object.assign(api.records.host,{canManageBudget:true,target:base==='P'?null:{provider:base.startsWith('X')?'fabrikam':'standalone',subject_type:base==='XT'?'tenant':base==='XH'?'hq_pool':'account',subject_id:base==='XH'?'cost-hq-a':base==='XP'?'cost-account-a':base==='XI'?'cost-account-b':'cost-tenant-a'}});
 api.records.budget.primary_budget=structuredClone(api.records.budget.primary_budget);api.records.reporting.primary_budget=structuredClone(api.records.reporting.primary_budget);
 const control={loseResponse:false,dropBeforeWrite:false,failConfirmation:false,normalizedCap:null as number|null,forcedConflict:false};
 const budgetDefault=base==='P'?100:125.5;
 const writes=[] as Array<Record<string,unknown>>;
 const read=api.read.bind(api);
 api.read=(view,url)=>{
  const result=read(view,url);
  if(view==='summary'&&result){const summary=result as typeof api.records.summary,cap=api.records.budget.tenant_cap_usd,month=api.records.budget.primary_budget.recorded_monthly_cost_usd;summary.budget={...summary.budget,tenant_cap_usd:cap,tenant_cap_usd_exact:String(cap),limit_usd:cap,remaining_usd:cap-month,remaining_usd_exact:String(cap-month),percent_used:cap>0?month/cap*100:0};}
  if(view==='reporting'&&result){const report=result as typeof api.records.reporting,cap=api.records.budget.primary_budget.effective_cap_usd;report.primary_budget={...report.primary_budget,effective_cap_usd:cap,effective_cap_usd_exact:String(cap)};}
  return result;
 };
 async function fetch(url:URL,method='GET',body:unknown=null){
  if(method==='GET')return readFetch(url,method,body);
  const view=url.pathname.split('/').at(-1)??'';
  if(view!=='cap')return{status:501,json:{message:'Unsupported fixture domain'},loseResponse:false};
  api.calls.push({view,method,url:new URL(url),body:structuredClone(body)});
  const payload=body as Record<string,unknown>,fields=payload.fields as Record<string,unknown>|undefined;
  const scoped=fields!==undefined;
  const value=scoped?fields.monthly_budget_usd:payload.tenant_cap_usd;
  if(value!==null&&(typeof value!=='number'||!Number.isFinite(value)||value<.01))return{status:422,json:{message:'Invalid cap'},loseResponse:false};
  if(control.forcedConflict||(scoped&&payload.expected_lock_version!==api.records.policy.lockVersion))return{status:409,json:{message:'Scoped configuration changed; reload before saving.'},loseResponse:false};
  if(control.dropBeforeWrite){control.dropBeforeWrite=false;return{status:200,json:{},loseResponse:true};}
  const failure=api.failures.get('cap');await api.beforeWrite('cap',body);
  if(failure)return{status:failure,json:{message:'Cap update rejected.',outcome:'rejected'},loseResponse:false};
  writes.push(structuredClone(payload));
  const accepted=control.normalizedCap??value as number|null;
  if(scoped){api.records.policy.monthlyBudgetUsd=accepted;api.records.policy.lockVersion++;}
  api.records.budget.monthly_budget_usd=accepted;
  api.records.budget.effective_monthly_budget_usd=accepted??budgetDefault;
  api.records.budget.tenant_cap_usd=accepted??budgetDefault;
  api.records.budget.tenant_cap_usd_exact=String(accepted??budgetDefault);
  api.records.budget.primary_budget.effective_cap_usd=accepted??budgetDefault;
  api.records.budget.primary_budget.effective_cap_usd_exact=String(accepted??budgetDefault);
  api.records.budget.policy_lock_version++;
  if(control.failConfirmation)api.failures.set('budget',503);
  const lost=control.loseResponse;control.loseResponse=false;
  return{status:200,json:structuredClone(scoped?api.records.policy:api.records.budget),loseResponse:lost};
 }
 return Object.assign(api,{fetch,writes,control});
}

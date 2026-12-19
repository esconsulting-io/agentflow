import {costTemplateApi} from './cost-template-api.ts';
import type {CostFixtureBase} from './cost-api.ts';
export function costPartitionApi(base:CostFixtureBase='XP'){
 const api=costTemplateApi(base),previous=api.fetch.bind(api),partitionWrites:Array<Record<string,unknown>>=[];
 const partitionControl={loseResponse:false,dropBeforeWrite:false,failConfirmation:false,failReporting:false};
 if(base==='XP'){api.records.policy.monthlyBudgetUsd=25.5;api.records.budget.monthly_budget_usd=25.5;}
 const accountSubject={provider:'fabrikam',subject_type:'account',subject_id:base==='XI'?'cost-account-b':'cost-account-a',display_name:null},poolSubject={provider:'fabrikam',subject_type:'hq_pool',subject_id:'cost-hq-a',display_name:null};
 async function fetch(url:URL,method='GET',body:unknown=null){
  if(method==='GET'||url.pathname.split('/').at(-1)!=='partition')return previous(url,method,body);
  api.calls.push({view:'partition',method,url:new URL(url),body:structuredClone(body)});
  const value=body as {expected_lock_version:number;fields:{pool_enabled?:boolean;partition_mode?:'independent'|'inherit'}};
  if(value.expected_lock_version!==api.records.policy.lockVersion)return{status:409,json:{message:'Partition changed. Reload saved partition before retrying.'}};
  const fields=Object.keys(value.fields);if(fields.length!==1||fields[0]!=='pool_enabled'&&fields[0]!=='partition_mode')return{status:422,json:{message:'Partition fields rejected.',outcome:'rejected'}};
  const failure=api.failures.get('setPartition');await api.beforeWrite('partition',body);
  if(failure)return{status:failure,json:{message:'Partition update rejected.',outcome:'rejected'}};
  if(partitionControl.dropBeforeWrite){partitionControl.dropBeforeWrite=false;return{status:200,json:{},loseResponse:true};}
  partitionWrites.push(structuredClone(value));if(value.fields.pool_enabled!==undefined)api.records.policy.poolEnabled=value.fields.pool_enabled;
  if(value.fields.partition_mode!==undefined){
   const own=value.fields.partition_mode==='independent',cap=own?api.records.policy.monthlyBudgetUsd??25.5:125.5,month=own?10:80;
   api.records.policy.partitionMode=own?'independent':null;
   Object.assign(api.records.budget,{effective_monthly_budget_usd:cap,tenant_cap_usd:cap,tenant_cap_usd_exact:String(cap)});
   Object.assign(api.records.budget.primary_budget,{subject:structuredClone(own?accountSubject:poolSubject),effective_cap_usd:cap,effective_cap_usd_exact:String(cap),recorded_monthly_cost_usd:month,recorded_monthly_cost_usd_exact:String(month),committed_cost_usd:month,committed_cost_usd_exact:String(month),remaining_usd:cap-month,remaining_usd_exact:String(cap-month),percent_used:month/cap*100});
   api.records.reporting.primary_budget=structuredClone(api.records.budget.primary_budget);
  }
  api.records.policy.lockVersion++;
  if(partitionControl.failConfirmation)api.failures.set('budget',503);if(partitionControl.failReporting)api.failures.set('reporting',503);
  const lost=partitionControl.loseResponse;partitionControl.loseResponse=false;return{status:200,json:structuredClone(api.records.policy),loseResponse:lost};
 }
 return Object.assign(api,{fetch,partitionWrites,partitionControl});
}

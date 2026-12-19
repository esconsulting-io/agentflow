import {costObject,parseCostBudget,parseCostPolicy,parseCostReporting,parseCostSummary,parseCostUserBudget} from './cost.ts';
import type {CostBudget,CostPolicy,CostRange,CostReporting,CostSummary,CostUserBudget} from './cost';
import type { ScopeRefResponse as ScopeRef } from '@es-agentflow/sdk';
import { parseUsageUserBreakdown } from "./responses/usage.ts";
import type {CostUserBreakdown} from './cost';

export type SdkCostBudget=CostBudget&{explicit_cap_known:boolean};
export type SdkCostUserBudget=CostUserBudget&{explicit_cap_known:boolean};

export function costSdkServerIdentity(value:unknown):{tenantId:string;userId:string|null}{
 const raw=costObject(value);
 if(typeof raw.tenant_name!=='string'||!raw.tenant_name.trim()||!Object.hasOwn(raw,'user_id')||raw.user_id!==null&&(typeof raw.user_id!=='string'||!raw.user_id.trim()))throw new Error('Could not verify the Cost session identity.');
 return {tenantId:raw.tenant_name,userId:raw.user_id as string|null};
}

function usageTotals(value:unknown){
 const totals=costObject(value);
 if(['cost_usd','input_tokens','output_tokens','requests'].some(key=>typeof totals[key]!=='number'||!Number.isFinite(totals[key])))throw new Error('Cost usage totals are incomplete.');
 if(!Number.isSafeInteger(totals.requests)||(totals.requests as number)<0)throw new Error('Invalid Cost request count.');
}
export function costSdkSummary(value:unknown,range:CostRange):CostSummary{
 const raw=costObject(value),totals=costObject(raw.totals),budget=costObject(raw.budget);
 if(raw.range!==range||typeof raw.since!=='string'||!Number.isFinite(Date.parse(raw.since)))throw new Error('Cost summary belongs to another range.');
 usageTotals(totals);
 if(['tenant_cap_usd','recorded_monthly_cost_usd','remaining_usd','percent_used'].some(key=>typeof budget[key]!=='number'||!Number.isFinite(budget[key])))throw new Error('Cost summary budget is incomplete.');
 return parseCostSummary(raw);
}
export function costSdkUserDetail(value:unknown,userId:string,range:CostRange):CostUserBreakdown{
 const raw=costObject(value);
 if(raw.user_id!==userId||!userId.trim()||raw.range!==range||typeof raw.since!=='string'||!Number.isFinite(Date.parse(raw.since)))throw new Error('Cost detail belongs to another user or range.');
 usageTotals(raw.totals);
 return parseUsageUserBreakdown({...raw,by_model:raw.by_model??[]});
}

export function costSdkBudget(value:unknown):SdkCostBudget{
 const raw=costObject(value),known=Object.hasOwn(raw,'monthly_budget_usd');
 return {...parseCostBudget({...raw,monthly_budget_usd:known?raw.monthly_budget_usd:null}),explicit_cap_known:known};
}

export function costSdkUserBudget(value:unknown,userId:string):SdkCostUserBudget{
 const raw=costObject(value),known=Object.hasOwn(raw,'monthly_budget_usd');
 if(raw.user_id!==userId||!userId.trim())throw new Error('Saved user cap belongs to another user.');
 const parsed=parseCostUserBudget({...raw,monthly_budget_usd:known?raw.monthly_budget_usd:null,effective_monthly_budget_usd:raw.user_cap_usd});
 for(const key of ['current_spend_usd','remaining_usd','percent_used']as const){
  if(Object.hasOwn(raw,key)){
   const number=raw[key];if(number!==null&&(typeof number!=='number'||!Number.isFinite(number)))throw new Error('Invalid saved user cap diagnostics.');
   parsed[key]=number as number|null;
  }
 }
 return {...parsed,explicit_cap_known:known};
}

export function costSdkPolicy(value:unknown,target:ScopeRef):CostPolicy{
 const raw=costObject(value);
 if(raw.provider_id!==target.provider||raw.scope_type!==target.scope_type||raw.scope_id!==target.scope_id)throw new Error('Saved Cost policy belongs to another scope.');
 if(!Object.hasOwn(raw,'override'))throw new Error('Saved Cost policy metadata is incomplete.');
 if(raw.override===null)return {lockVersion:0,monthlyBudgetUsd:null,partitionMode:null,poolEnabled:null};
 const override=costObject(raw.override),document=costObject(override.override_document);
 if(override.provider!==target.provider||override.scope_type!==target.scope_type||override.scope_id!==target.scope_id||typeof override.lock_version!=='number'||!Number.isSafeInteger(override.lock_version)||override.lock_version<0)throw new Error('Invalid saved Cost policy identity or revision.');
 const budget=Object.hasOwn(document,'budget')?costObject(document.budget):{};
 const monthly=Object.hasOwn(budget,'monthly_budget_usd')?budget.monthly_budget_usd:null;
 const mode=Object.hasOwn(budget,'partition_mode')?budget.partition_mode:null;
 const pool=Object.hasOwn(budget,'pool_enabled')?budget.pool_enabled:null;
 if(mode!==null&&mode!=='inherit'&&mode!=='independent')throw new Error('Invalid saved Cost partition mode.');
 return parseCostPolicy({lockVersion:override.lock_version,monthlyBudgetUsd:monthly,partitionMode:mode==='independent'?'independent':null,poolEnabled:pool});
}

export function costSdkReportingWithoutAuthority(value:unknown):CostReporting{
 const raw=costObject(value),primary=costObject(raw.primary_budget),subject=costObject(primary.subject);
 if(!['not_enrolled','unavailable'].includes(String(primary.authority_status))||typeof primary.enforcement_error!=='string'||!primary.enforcement_error.trim()||['provider','subject_type','subject_id'].some(key=>typeof subject[key]!=='string'||!(subject[key] as string).trim()))throw new Error('Invalid unavailable Cost authority report.');
 if(primary.effective_cap_usd!=null||primary.remaining_usd!=null||primary.authorized_monthly_cost_usd!=null)throw new Error('Unavailable Cost authority cannot claim a live balance.');
 return parseCostReporting(raw);
}

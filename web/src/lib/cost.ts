import { routedViews } from './routed-views.ts';
import { parseTenantBudget, parseUsageEnforcementReconciliation, parseUsageSummary, parseUserBudget } from "./responses/usage.ts";
import type { TenantBudget, UsageEnforcementReconciliation, UsageSummary, UsageUserBreakdown } from "./responses/usage.ts";
import type { UserBudget } from "./responses/usage.ts";
import type {CostPartitionUpdate} from './cost-partition';
import type {CostTemplate,CostTemplateUpdate} from './cost-template';
import type { WorkspaceContext } from './workspace-scope';
import { costCachingData, type CostCachingData } from './cost-caching.ts';

export const costPath = routedViews.cost.path;
export const costRanges = [{value:'mtd',label:'This month'},{value:'7d',label:'Last 7 days'},{value:'30d',label:'Last 30 days'},{value:'90d',label:'Last 90 days'},{value:'all',label:'All time'}] as const;
export type CostRange = typeof costRanges[number]['value'];
export type CostPresentation = 'package' | 'scoped';
export type CostSubject={provider:string;subject_type:string;subject_id:string};
export type CostHost = {enabled:boolean;state:'ready'|'checking'|'target-selection'|'provisioning'|'verification-error';canManageTenant:boolean|null;canManageBudget?:boolean;target?:CostSubject|null;presentation:CostPresentation;pooledBudgets:boolean;clock:string;tenantId:string;authEpoch:number;capabilities:string[]};
export type CostSummary = UsageSummary & { caching: CostCachingData };
export type CostCachingReport = {
  range: CostRange;
  caching: CostCachingData;
  coverage?: { since: string; limited: boolean };
};
export type ScopedCachingResult = CostCachingReport | { status: 'summary' | 'tenant-required' | 'refreshing' } | null;
export type CostBudget = TenantBudget&{explicit_cap_known?:boolean};
export type CostEnforcement = UsageEnforcementReconciliation;
export type CostUserBreakdown = UsageUserBreakdown;
export type CostPolicy = {lockVersion:number;monthlyBudgetUsd:number|null;partitionMode:'independent'|null;poolEnabled:boolean|null};
export type CostReporting = {since:string;before:string;reporting_only:boolean;primary_budget:Record<string,unknown>;rollups:Record<string,unknown>[];lineage:Record<string,unknown>[]};
export type CostCapUpdate={kind:'tenant';value:number|null}|{kind:'scoped';value:number|null;expectedLockVersion:number};
export type CostBudgetConfirmation={budget:CostBudget;policy:CostPolicy|null;explicit:number|null};
export type CostUserBudget=UserBudget&{current_spend_usd?:number|null;remaining_usd?:number|null;percent_used?:number|null;can_update?:boolean|null;explicit_cap_known?:boolean};
export type CostUserConfirmation={user:CostUserBudget;budgetSummary:CostSummary;enforcement:CostEnforcement|null;revision:number};
export interface CostRepository {
 readonly mode:'demo'|'live';readonly key:string;
 readonly sessionKey?:string;
 forHost?(host:CostHost):CostRepository;
 cachedHost?():CostHost|null;
 subscribeHost?(listener:(host:CostHost)=>void):()=>void;
 hostInitial?(signal:AbortSignal):Promise<CostHost>;
 warmUp?():void;
 retire?():void;
 host(signal:AbortSignal):Promise<CostHost>;
 summary(range:CostRange,signal:AbortSignal):Promise<CostSummary>;
 readonly cachingScopeLabel?: string;
 scopedCaching?(range: CostRange, signal: AbortSignal): Promise<ScopedCachingResult>;
 budget(signal:AbortSignal):Promise<CostBudget>;
 enforcement(signal:AbortSignal):Promise<CostEnforcement>;
 reporting(window:number|'mtd',signal:AbortSignal):Promise<CostReporting>;
 policy(signal:AbortSignal):Promise<CostPolicy>;
 template(signal:AbortSignal):Promise<CostTemplate>;
 setTemplate(update:CostTemplateUpdate,signal:AbortSignal):Promise<void>;
 setPartition(update:CostPartitionUpdate,signal:AbortSignal):Promise<void>;
 userDetail(userId:string,range:CostRange,signal:AbortSignal):Promise<CostUserBreakdown>;
 setCap(update:CostCapUpdate,signal:AbortSignal):Promise<void>;
 userBudget(userId:string,signal:AbortSignal):Promise<CostUserBudget>;
 setUserCap(userId:string,value:number|null,signal:AbortSignal):Promise<void>;
}
export function costContextKey(context:WorkspaceContext):string {
 return JSON.stringify([context.provider.provider_id,context.path?.scope??null,context.path?.path??[]]);
}
export function reportingDays(range:Exclude<CostRange,'mtd'>):number {return range==='all'?365:Number(range.slice(0,-1));}
export function isCostRange(value:unknown):value is CostRange{return costRanges.some(r=>r.value===value);}
export const costMoney=(value:number|null|undefined)=>value==null?'—':new Intl.NumberFormat('en-US',{style:'currency',currency:'USD',maximumFractionDigits:2}).format(value);
export const costCount=(value:number|null|undefined)=>value==null?'—':new Intl.NumberFormat('en-US').format(value);
export function costObject(value:unknown):Record<string,unknown>{if(!value||typeof value!=='object'||Array.isArray(value))throw new Error('Invalid Cost response.');return value as Record<string,unknown>;}
export function parseCostHost(value:unknown):CostHost {
 const v=costObject(value);
 if(typeof v.enabled!=='boolean'||!['ready','checking','target-selection','provisioning','verification-error'].includes(String(v.state))||v.canManageTenant!==null&&typeof v.canManageTenant!=='boolean'||!['package','scoped'].includes(String(v.presentation))||typeof v.pooledBudgets!=='boolean'||typeof v.clock!=='string'||typeof v.tenantId!=='string'||v.state==='ready'&&!v.tenantId.trim()||typeof v.authEpoch!=='number'||!Number.isSafeInteger(v.authEpoch)||v.authEpoch<0||!Array.isArray(v.capabilities)||v.capabilities.some(x=>typeof x!=='string'))throw new Error('Invalid Cost workspace.');
 if(v.canManageBudget!==undefined&&typeof v.canManageBudget!=='boolean')throw new Error('Invalid Cost budget permission.');
 if(v.target!=null){const target=costObject(v.target);if(['provider','subject_type','subject_id'].some(key=>typeof target[key]!=='string'||!(target[key] as string).trim()))throw new Error('Invalid Cost target.');}
 return v as unknown as CostHost;
}
export function parseCostSummary(value:unknown):CostSummary {
 const v=costObject(value);
 const parsed=parseUsageSummary({...v,by_day:v.by_day??[],by_day_model:v.by_day_model??[],by_model:v.by_model??[],by_agent:v.by_agent??[],by_user:v.by_user??[]});
 const rawUsers=v.by_user;if(Array.isArray(rawUsers))parsed.by_user=parsed.by_user.map((row,index)=>costObject(rawUsers[index]).monthly_budget_usd===null?{...row,monthly_budget_usd:null}:row);
 return {...parsed,by_day:[...parsed.by_day].sort((a,b)=>a.date.localeCompare(b.date)),caching:costCachingData(v,parsed.comparison)};
}
export function parseCostUserBudget(value:unknown):CostUserBudget {
 const raw=costObject(value);
 if(typeof raw.user_id!=='string'||!raw.user_id.trim()||typeof raw.user_cap_usd!=='number'||!Number.isFinite(raw.user_cap_usd)||!Object.hasOwn(raw,'monthly_budget_usd')||raw.monthly_budget_usd!==null&&(typeof raw.monthly_budget_usd!=='number'||!Number.isFinite(raw.monthly_budget_usd))||raw.can_update!=null&&typeof raw.can_update!=='boolean')throw new Error('Invalid saved user cap.');
 return {...parseUserBudget(raw),monthly_budget_usd:raw.monthly_budget_usd as number|null,...(Object.hasOwn(raw,'can_update')?{can_update:raw.can_update as boolean|null}:{})};
}
export function parseCostBudget(value:unknown):CostBudget {
 const raw=costObject(value),primary=costObject(raw.primary_budget),subject=costObject(primary.subject);
 if(typeof raw.tenant_cap_usd!=='number'||!Number.isFinite(raw.tenant_cap_usd)||typeof primary.effective_cap_usd!=='number'||!Number.isFinite(primary.effective_cap_usd)||['provider','subject_type','subject_id'].some(key=>typeof subject[key]!=='string'||!(subject[key] as string).trim()))throw new Error('Invalid resolved Cost budget.');
 const parsed=parseTenantBudget(raw);
 if(Object.hasOwn(raw,'monthly_budget_usd')){
  const explicit=raw.monthly_budget_usd;
  if(explicit!==null&&(typeof explicit!=='number'||!Number.isFinite(explicit)))throw new Error('Invalid explicit Cost cap.');
  return {...parsed,monthly_budget_usd:explicit as number|null};
 }
 return parsed;
}
export const parseCostEnforcement=parseUsageEnforcementReconciliation;
export function parseCostReporting(value:unknown):CostReporting {
 const v=costObject(value);
 if(typeof v.since!=='string'||typeof v.before!=='string'||v.reporting_only!==true||!Array.isArray(v.rollups)||!Array.isArray(v.lineage))throw new Error('Invalid Cost reporting response.');
 costObject(v.primary_budget);for(const row of [...v.rollups,...v.lineage])costObject(row);
 return v as unknown as CostReporting;
}
export function parseCostPolicy(value:unknown):CostPolicy {
 const v=costObject(value);
 if(typeof v.lockVersion!=='number'||!Number.isInteger(v.lockVersion)||v.lockVersion<0||v.monthlyBudgetUsd!==null&&(typeof v.monthlyBudgetUsd!=='number'||!Number.isFinite(v.monthlyBudgetUsd))||v.partitionMode!==null&&v.partitionMode!=='independent'||v.poolEnabled!==null&&typeof v.poolEnabled!=='boolean')throw new Error('Invalid Cost policy response.');
 return v as unknown as CostPolicy;
}

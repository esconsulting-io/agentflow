import {enforcementWire} from './sdk3-cost.ts';
export type CostFixtureBase = 'P' | 'N' | 'XT' | 'XH' | 'XP' | 'XI';
export const costClock = '2026-04-15T12:00:00.000Z';
export function costDeferred() { let resolve!: () => void;const promise = new Promise<void>(r => { resolve = r; });return { promise, resolve }; }
const exact = (n: number) => String(n);
const totals = (cost: number, requests = 40) => ({ cost_usd: cost, cost_usd_exact: exact(cost), requests, failed_requests: 0, input_tokens: requests ? 1200 : 0, output_tokens: requests ? 400 : 0, total_tokens: requests ? 1600 : 0, cached_tokens: 0, cache_write_tokens: 0, reasoning_tokens: 0 });
function summarySeed(cost = 84.125) {
 const days = ['2026-04-12','2026-04-13','2026-04-14'];
 const prices = [30,20,15,10,5,4.125].map(n => n * cost / 84.125);
 const models = prices.map((n,i) => ({ provider: `synthetic-provider-${i % 2}`, model: `synthetic-model-${i+1}`, cost_usd:n,cost_usd_exact:exact(n),requests:i+1,input_tokens:200,output_tokens:60,cached_tokens:0,cache_write_tokens:0,uncached_input_tokens:200,cache_hit_rate:0 }));
 const dayCosts = [12.125,32,40].map(n => n * cost / 84.125);
 const byDay = days.map((date,i) => ({ date, cost_usd:dayCosts[i],cost_usd_exact:exact(dayCosts[i]),input_tokens:400,output_tokens:i===2?134:133,requests:i===2?14:13 }));
 const users = [50,34.125].map((n,i) => ({ user_id:`cost-user-${i+1}` as string|null,principal_type:'human',cost_usd:n*cost/84.125,cost_usd_exact:exact(n*cost/84.125),requests:20,budget_editable:true,user_cap_usd:20,user_cap_usd_exact:'20',tenant_cap_usd:40,tenant_cap_usd_exact:'40',monthly_budget_usd:i?null:20,effective_monthly_budget_usd:20,recorded_monthly_cost_usd:i?3.125:15,recorded_monthly_cost_usd_exact:i?'3.125':'15',monthly_spend_usd:i?3.125:15,live_monthly_spend_usd:i?3.125:15,durable_monthly_spend_usd:i?3.125:15,monthly_spend_source:'durable',monthly_spend_drift_usd:0,monthly_remaining_usd:i?16.875:5,monthly_percent_used:i?15.625:75,user_cap_remaining_usd:i?16.875:5,user_cap_remaining_usd_exact:i?'16.875':'5',user_cap_percent_used:i?15.625:75 }));
 return { range:'30d',since:'2026-03-16T12:00:00.000Z',totals:totals(cost),budget:{ tenant_cap_usd:40,tenant_cap_usd_exact:'40',recorded_monthly_cost_usd:18.125,recorded_monthly_cost_usd_exact:'18.125',limit_usd:40,current_spend_usd:18.125,remaining_usd:21.875,remaining_usd_exact:'21.875',percent_used:45.3125,live_spend_usd:18.125,durable_spend_usd:18.125,spend_source:'durable',spend_drift_usd:0 },by_day:byDay,by_day_model:days.flatMap((date,i) => models.map(row => ({ ...row,date,cost_usd:row.cost_usd*dayCosts[i]/cost,cost_usd_exact:exact(row.cost_usd*dayCosts[i]/cost) }))),by_model:models,by_agent:[{ agent_id:'cost-agent-a',agent_name:'Synthetic guide',cost_usd:50*cost/84.125,cost_usd_exact:exact(50*cost/84.125),requests:20 },{ agent_id:'cost-agent-b',agent_name:'Synthetic assistant',cost_usd:34.125*cost/84.125,cost_usd_exact:exact(34.125*cost/84.125),requests:20 }],by_user:users };
}
export function costApi(base: CostFixtureBase = 'P') {
 const scoped = base !== 'P', fabrikam = base.startsWith('X');
 const subjectType = base === 'XP' || base === 'XH' ? 'hq_pool' : base === 'XI' || base === 'N' ? 'account' : 'tenant';
 const subject = {provider:fabrikam?'fabrikam':'standalone',subject_type:subjectType,subject_id:base==='XP'||base==='XH'?'cost-hq-a':base==='XI'?'cost-account-b':'cost-tenant-a',display_name:null};
 const cap = base==='XT'?100.5:base==='XI'?25.5:base==='XP'||base==='XH'?125.5:40;
 const monthly = base==='XT'?100.5:base==='XI'?10:base==='XP'||base==='XH'?80:18.125;
 const primary = {subject,effective_cap_usd:cap,effective_cap_usd_exact:exact(cap),recorded_monthly_cost_usd:monthly,recorded_monthly_cost_usd_exact:exact(monthly),authorized_monthly_cost_usd:monthly+7,authorized_monthly_cost_usd_exact:exact(monthly+7),committed_cost_usd:monthly,committed_cost_usd_exact:exact(monthly),unsettled_reserved_usd:3,unsettled_reserved_usd_exact:'3',outstanding_granted_usd:2,outstanding_granted_usd_exact:'2',retained_recovery_usd:2,retained_recovery_usd_exact:'2',remaining_usd:cap-monthly-7,remaining_usd_exact:exact(cap-monthly-7),percent_used:(monthly+7)/cap*100,over_limit:false,source:{kind:'policy_template'},enforceable:true};
 const records = {
  host:{ enabled:true,state:'ready',canManageTenant:true as boolean|null,presentation:scoped?'scoped':'package',pooledBudgets:fabrikam,fixtureBase:base,clock:costClock,capabilities:['summary','budget','enforcement','reporting','policy','template','userDetail','setTenantCap','setUserCap','setScopedCap','setTemplate','setPartition'],tenantId:'cost-tenant-a',authEpoch:1 },
  summary:summarySeed(base==='XT'?210.5:base==='XH'?110:base==='XP'?60:base==='XI'?30:84.125),
  budget:{tenant_cap_usd:cap,tenant_cap_usd_exact:exact(cap),monthly_budget_usd:base==='XT'||base==='XP'||base==='XH'?null:cap,effective_monthly_budget_usd:cap,period_resets_at:'2026-05-01T00:00:00.000Z',enforcement_mode:'hard_stop',reservation_usd:3,admission_strategy:'synthetic',user_budget_enabled:!fabrikam,policy_id:'synthetic-policy',policy_version:2,policy_lock_version:4,policy_digest:'synthetic-digest',counter_rules:{},available_counter_rule_types:[],primary_budget:primary},
  policy:{lockVersion:4,monthlyBudgetUsd:base==='XP'?25.5:base==='XI'?25.5:null,partitionMode:base==='XI'?'independent':null,poolEnabled:null as boolean|null},
  template:{policy_id:'fabrikam-independent-account',version:2,lock_version:4,digest:'synthetic-digest',document:{schema_version:1,monthly_cap_usd:'125.50',user_budget_enabled:false,user_monthly_cap_usd:null,counter_rules:{retained:{counter_kind:'agent',selector:{agent_id:'synthetic'},monthly_cap_usd:'10',schema_version:1,enabled:true,label:'Retained rule'}}}},
  reporting:{since:'2026-03-16T12:00:00.000Z',before:costClock,reporting_only:true,primary_budget:primary,rollups:[{rollup_schema:'total',dimensions:{},cost_usd:210.5,cost_usd_exact:'210.5',embedding_cost_usd:0,embedding_cost_usd_exact:'0',requests:40,input_tokens:1200,output_tokens:400,cached_tokens:0,cache_write_tokens:0,reasoning_tokens:0}],lineage:[['cost-hq-a','Synthetic HQ',20,90],['cost-account-a','Synthetic location A',60,0],['cost-account-b','Synthetic location B',30,0]].map(([id,name,direct,desc])=>({provider:'fabrikam',subject_type:'account',subject_id:id,display_name:name,direct_cost_usd:direct,direct_cost_usd_exact:exact(Number(direct)),descendant_cost_usd:desc,descendant_cost_usd_exact:exact(Number(desc)),direct_requests:10,descendant_requests:desc?20:0}))},
  enforcement:enforcementWire({tenant_name:'cost-tenant-a',period_start:'2026-04-01T00:00:00Z',tenant:{principal_id:null,principal_kind:'system',recorded_spend_usd:18.125,recorded_spend_usd_exact:'18.125',pending_spend_usd:1,pending_spend_usd_exact:'1',reserved_spend_usd:2,reserved_spend_usd_exact:'2',enforcement_spend_usd:21.125,enforcement_spend_usd_exact:'21.125',cap_usd:40,cap_usd_exact:'40',can_update:true},principals:[]},subject),
 };
 const api = {base,records,calls:[] as Array<{view:string;method:string;url:URL;body:unknown}>,failures:new Map<string,number>(),beforeRead:async(_view:string,_url:URL)=>{},beforeWrite:async(_view:string,_body:unknown)=>{},
  read(view:string,url:URL){
   if(view==='userDetail'){
    const selected=structuredClone(records.summary.by_model.slice(0,2)),sum=selected.reduce((n,row)=>n+row.cost_usd,0),spend=url.searchParams.get('userId')==='cost-user-2'?9.5:17.25;
    return {range:url.searchParams.get('range')??'30d',since:records.summary.since,user_id:url.searchParams.get('userId')??'',totals:totals(selected.length?spend:0,selected.length?6:0),by_model:selected.map(row=>({...row,cost_usd:sum?row.cost_usd/sum*spend:0,cost_usd_exact:String(sum?row.cost_usd/sum*spend:0),requests:3}))};
   }
   const data = structuredClone(records[view as keyof typeof records]);
   if(view==='summary'&&data){const item=data as typeof records.summary;item.range=url.searchParams.get('range')??'30d';}
   return data;
  },
  async fetch(url:URL,method='GET',body:unknown=null){
   const view=url.pathname.split('/').at(-1)??'host';api.calls.push({view,method,url:new URL(url),body:structuredClone(body)});
   if(method!=='GET')return{status:501,json:{message:'Mutation domain not yet enabled in this fixture.'}};
   const failure=api.failures.get(view),data=api.read(view,url);await api.beforeRead(view,url);
   return failure?{status:failure,json:{message:`Synthetic ${view} failure`}}:data===undefined?{status:404,json:{message:'Unknown Cost fixture resource'}}:{status:200,json:data};
  },
  empty(){records.summary.totals=totals(0,0);records.summary.by_day=[];records.summary.by_day_model=[];records.summary.by_agent=[];records.summary.by_model=[];records.summary.by_user=[];},
  free(){api.empty();records.summary.totals=totals(0,4);records.summary.by_day=[{date:'2026-04-14',cost_usd:0,cost_usd_exact:'0',input_tokens:1200,output_tokens:400,requests:4}];}
 };return api;
}

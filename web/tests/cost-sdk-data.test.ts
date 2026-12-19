import test from 'node:test';
import assert from 'node:assert/strict';
import { parseTenantBudget, parseUserBudget, parseUsageUserBreakdown } from "../src/lib/responses/usage.ts";
import {costSdkBudget,costSdkPolicy,costSdkReportingWithoutAuthority,costSdkServerIdentity,costSdkSummary,costSdkUserBudget,costSdkUserDetail} from '../src/lib/cost-sdk-data.ts';
import {costReportingApi} from './fixtures/cost-reporting-api.ts';
const target={provider:'fabrikam',scope_type:'account',scope_id:'cost-account-b'};
function override(){return {provider_id:'fabrikam',scope_type:'account',scope_id:'cost-account-b',override:{provider:'fabrikam',scope_type:'account',scope_id:'cost-account-b',lock_version:7,override_document:{appearance:{retained:true},budget:{monthly_budget_usd:null,partition_mode:'inherit',pool_enabled:null}}}};}

test('Cost requires actual server tenant/user identity and never accepts defaults as an authenticated session',()=>{
 assert.deepEqual(costSdkServerIdentity({tenant_name:'server-tenant',user_id:'server-user'}),{tenantId:'server-tenant',userId:'server-user'});
 assert.deepEqual(costSdkServerIdentity({tenant_name:'server-tenant',user_id:null}),{tenantId:'server-tenant',userId:null});
 for(const value of [{},{tenant_name:null,user_id:null},{tenant_name:' ',user_id:'user'},{tenant_name:'tenant'},{tenant_name:'tenant',user_id:''}])assert.throws(()=>costSdkServerIdentity(value));
});
test('Cost keeps explicit null and precision from raw budget before SDK normalization, and distinguishes absent metadata',()=>{
 const raw=structuredClone(costReportingApi().records.budget);raw.monthly_budget_usd=null;
 assert.equal(parseTenantBudget(raw).monthly_budget_usd,null);
 const inherited=costSdkBudget(raw);assert.equal(inherited.monthly_budget_usd,null);assert.equal(inherited.explicit_cap_known,true);
 const explicit=costSdkBudget({...raw,monthly_budget_usd:17.015});assert.equal(explicit.monthly_budget_usd,17.015);assert.equal(explicit.primary_budget.effective_cap_usd,raw.primary_budget.effective_cap_usd);
 const oldWire={...raw} as Record<string,unknown>;delete oldWire.monthly_budget_usd;
 const unknown=costSdkBudget(oldWire);assert.equal(unknown.explicit_cap_known,false);assert.equal(unknown.monthly_budget_usd,null);
 assert.throws(()=>costSdkBudget({...raw,monthly_budget_usd:'17.015'}));
});
test('Cost accepts genuine zero usage and partial dimensions but does not turn malformed totals into SDK defaults',()=>{
 const api=costReportingApi();api.free();const raw=structuredClone(api.records.summary);assert.equal(costSdkSummary(raw,'30d').totals.cost_usd,0);
 const partial={...raw,by_model:undefined};assert.deepEqual(costSdkSummary(partial,'30d').by_model,[]);
 for(const value of [{...raw,totals:{}},{...raw,budget:{}},{...raw,range:'7d'},{...raw,since:'not-a-date'},{...raw,totals:{...raw.totals,requests:-1}}])assert.throws(()=>costSdkSummary(value,'30d'));
});
test('Cost user readback preserves inheritance, current diagnostics and eligibility without confusing another user',()=>{
 const raw=structuredClone(costReportingApi().users.get('cost-user-1')!);raw.monthly_budget_usd=null;raw.can_update=false;
 assert.equal(parseUserBudget(raw).monthly_budget_usd,null);
 const saved=costSdkUserBudget(raw,'cost-user-1');assert.equal(saved.monthly_budget_usd,null);assert.equal(saved.explicit_cap_known,true);assert.equal(saved.can_update,false);assert.equal(saved.current_spend_usd,raw.current_spend_usd);
 assert.equal((saved as typeof saved&{effective_monthly_budget_usd?:unknown}).effective_monthly_budget_usd,raw.user_cap_usd);
 const older={...raw} as Record<string,unknown>;delete older.monthly_budget_usd;delete older.can_update;
 const unknown=costSdkUserBudget(older,'cost-user-1');assert.equal(unknown.explicit_cap_known,false);assert.equal(Object.hasOwn(unknown,'can_update'),false);
 assert.throws(()=>costSdkUserBudget(raw,'other-user'));assert.throws(()=>costSdkUserBudget({...raw,can_update:'true'},'cost-user-1'));
 assert.throws(()=>costSdkUserBudget({...raw,current_spend_usd:'unknown'},'cost-user-1'));
});
test('Cost attributed detail preserves genuine zero totals and rejects SDK-defaulted or mismatched usage',()=>{
 const api=costReportingApi(),raw=api.read('userDetail',new URL('https://fixture.invalid?userId=cost-user-1&range=7d')) as {user_id:string;range:string;since:string;totals:Record<string,unknown>;by_model:unknown[]};
 assert.equal(parseUsageUserBreakdown({...raw,totals:{}}).totals.cost_usd,0);
 assert.throws(()=>costSdkUserDetail({...raw,totals:{}},'cost-user-1','7d'),/totals/);
 for(const value of [{...raw,user_id:'other-user'},{...raw,range:'30d'},{...raw,since:'unknown'}])assert.throws(()=>costSdkUserDetail(value,'cost-user-1','7d'));
 const zero={...raw,totals:{...raw.totals,cost_usd:0,cost_usd_exact:'0',input_tokens:0,output_tokens:0,requests:0},by_model:undefined};
 assert.equal(costSdkUserDetail(zero,'cost-user-1','7d').totals.cost_usd,0);assert.deepEqual(costSdkUserDetail(zero,'cost-user-1','7d').by_model,[]);
});
test('Cost policy proves empty local inheritance but rejects missing identity, revisions and malformed fields',()=>{
 const raw=override();assert.deepEqual(costSdkPolicy(raw,target),{lockVersion:7,monthlyBudgetUsd:null,partitionMode:null,poolEnabled:null});
 assert.deepEqual(costSdkPolicy({...raw,override:null},target),{lockVersion:0,monthlyBudgetUsd:null,partitionMode:null,poolEnabled:null});
 assert.equal(costSdkPolicy({...raw,override:{...raw.override,override_document:{budget:{monthly_budget_usd:25.015,partition_mode:'independent',pool_enabled:false}}}},target).monthlyBudgetUsd,25.015);
 for(const value of [{...raw,provider_id:'other'},{...raw,override:{...raw.override,scope_id:'other'}},{...raw,override:{...raw.override,lock_version:undefined}},{...raw,override:{...raw.override,override_document:{budget:{partition_mode:'unexpected'}}}},{...raw,override:{...raw.override,override_document:{budget:{pool_enabled:'false'}}}}])assert.throws(()=>costSdkPolicy(value,target));
 const missing={...raw} as Record<string,unknown>;delete missing.override;assert.throws(()=>costSdkPolicy(missing,target));
 assert.deepEqual(raw.override.override_document.appearance,{retained:true});
});
test('Cost keeps valid reporting-only accounting without manufacturing unavailable enforcement balances',()=>{
 const raw=structuredClone(costReportingApi('XI').records.reporting);
 const unavailable={...raw,primary_budget:{subject:raw.primary_budget.subject,recorded_monthly_cost_usd:10,recorded_monthly_cost_usd_exact:'10',authority_status:'not_enrolled',enforcement_error:'Authority is not enrolled.'}};
 const report=costSdkReportingWithoutAuthority(unavailable);assert.equal(report.primary_budget.effective_cap_usd,undefined);assert.equal(report.primary_budget.authority_status,'not_enrolled');assert.deepEqual(report.rollups,raw.rollups);
 assert.throws(()=>costSdkReportingWithoutAuthority({...unavailable,primary_budget:{...unavailable.primary_budget,effective_cap_usd:0}}));
 assert.throws(()=>costSdkReportingWithoutAuthority({...unavailable,primary_budget:{...unavailable.primary_budget,authority_status:'unknown'}}));
 assert.throws(()=>costSdkReportingWithoutAuthority({...unavailable,primary_budget:{...unavailable.primary_budget,subject:{provider:'fabrikam'}}}));
 assert.throws(()=>costSdkReportingWithoutAuthority({...unavailable,reporting_only:false}));
});

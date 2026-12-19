import test from 'node:test';
import assert from 'node:assert/strict';
import {parseCostUserBudget,parseCostSummary,parseCostHost,parseCostEnforcement} from '../src/lib/cost.ts';
import {canEditCostUser} from '../src/lib/cost-user-budget.ts';
import {costUserRows} from '../src/lib/cost-breakdown.ts';
import {createDemoCostRepository} from '../src/lib/demo-cost-repository.ts';
import {costUserApi} from './fixtures/cost-user-api.ts';
import {defaultDemoContext} from '../src/lib/demo-scope-directory.ts';
import type {UsageEnforcementDiagnostic} from '../src/lib/responses/usage.ts';

test('user-cap parsing retains inherited null independently of the effective cap',()=>{
 const api=costUserApi(),user=parseCostUserBudget(api.users.get('cost-user-2'));
 assert.equal(user.monthly_budget_usd,null);assert.equal(user.user_cap_usd,20);
 assert.equal(parseCostSummary(api.records.summary).by_user[1].monthly_budget_usd,null);
 assert.throws(()=>parseCostUserBudget({...api.users.get('cost-user-2'),monthly_budget_usd:undefined}));
});
test('authoritative user eligibility overrides stale summary permission and excludes unowned workflows',()=>{
 const api=costUserApi(),summary=parseCostSummary(api.records.summary),host=parseCostHost(api.records.host),enforcement=parseCostEnforcement(api.records.enforcement);
 enforcement.principals=[{...enforcement.primary_budget,principal_id:'cost-user-1',principal_kind:'human',can_update:false} as unknown as UsageEnforcementDiagnostic];
 const denied=costUserRows(summary,enforcement,'package')[0];assert.equal(denied.editable,false);assert.equal(canEditCostUser(host,denied),false);
 const row=costUserRows(summary,null,'package')[0];assert.equal(canEditCostUser(host,row),true);
 assert.equal(canEditCostUser({...host,canManageTenant:null},row),false);assert.equal(canEditCostUser({...host,presentation:'scoped',pooledBudgets:true},row),false);
 assert.equal(canEditCostUser(host,{...row,userId:null}),false);assert.equal(canEditCostUser({...host,capabilities:[]},row),false);
 assert.equal(canEditCostUser(host,row,{...parseCostUserBudget(api.users.get('cost-user-1')),can_update:false}),false);
});
test('user-cap transport freezes accepted ancestry and independently reads the selected saved user',async()=>{
 const api=costUserApi(),context=structuredClone(defaultDemoContext),path=JSON.stringify(context.path!.path),calls:Array<{url:URL;body:unknown}>=[];
 const repository=createDemoCostRepository(context,async(input,init)=>{
  const url=new URL(String(input),'https://preview.invalid'),body=init?.body?JSON.parse(String(init.body)):null;calls.push({url,body});const result=await api.fetch(url,init?.method??'GET',body);return Response.json(result.json,{status:result.status});
 });
 context.path!.path[0].scope_id='another-ancestor';context.path!.scope.scope_id='another-leaf';
 await repository.setUserCap('cost-user-1',12.015,new AbortController().signal);
 assert.deepEqual(calls[0].body,{user_id:'cost-user-1',user_cap_usd:12.015});assert.equal(calls[0].url.searchParams.get('path'),path);assert.equal(calls[0].url.searchParams.get('scopeId'),defaultDemoContext.path!.scope.scope_id);
 const saved=await repository.userBudget('cost-user-1',new AbortController().signal);assert.equal(saved.monthly_budget_usd,12.015);assert.equal(api.users.get('cost-user-2')!.monthly_budget_usd,null);
 saved.monthly_budget_usd=999;assert.equal((await repository.userBudget('cost-user-1',new AbortController().signal)).monthly_budget_usd,12.015);
});

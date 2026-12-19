import test from 'node:test';
import assert from 'node:assert/strict';
import {canEditCostTemplate,costTemplateUpdate,hasCostAccountDefault,parseCostTemplate} from '../src/lib/cost-template.ts';
import {parseCostHost} from '../src/lib/cost.ts';
import {costTemplateApi} from './fixtures/cost-template-api.ts';
import {createDemoCostRepository} from '../src/lib/demo-cost-repository.ts';
import {defaultDemoContext} from '../src/lib/demo-scope-directory.ts';
test('account default updates retain the complete template document and loaded lock without mutating the read',()=>{
 const template=parseCostTemplate(costTemplateApi().records.template),snapshot=structuredClone(template);
 const update=costTemplateUpdate(template,'125.125');
 assert.deepEqual(update,{expected_lock_version:4,document:{...snapshot.document,monthly_cap_usd:'125.125'}});
 update.document.counter_rules!.retained!.label='Changed request only';
 assert.deepEqual(template,snapshot);assert.equal(typeof template.document.monthly_cap_usd,'string');
 assert.throws(()=>parseCostTemplate({...snapshot,policy_id:'foreign-template'}));
});
test('account default editing requires current tenant authority in a pooled hierarchy and the template write capability',()=>{
 const host={...parseCostHost(costTemplateApi().records.host),target:{provider:'fabrikam',subject_type:'tenant',subject_id:'tenant-a'}};
 assert.equal(canEditCostTemplate(host),true);
 for(const kind of ['account','hq_pool'])assert.equal(hasCostAccountDefault({...host,target:{...host.target,subject_type:kind}}),false);
 assert.equal(canEditCostTemplate({...host,presentation:'package'}),false);
 assert.equal(canEditCostTemplate({...host,canManageTenant:null}),false);
 assert.equal(canEditCostTemplate({...host,canManageBudget:false}),false);
 assert.equal(canEditCostTemplate({...host,capabilities:host.capabilities.filter(value=>value!=='setTemplate')}),false);
});
test('template preview transport independently confirms the retained document at the boundary',async()=>{
 const api=costTemplateApi(),repository=createDemoCostRepository(defaultDemoContext,async(input,init)=>{
  const result=await api.fetch(new URL(String(input),'https://preview.invalid'),init?.method??'GET',init?.body?JSON.parse(String(init.body)):null);
  return Response.json(result.json,{status:result.status});
 });
 const signal=new AbortController().signal,before=await repository.template(signal);
 await repository.setTemplate(costTemplateUpdate(before,'0.015'),signal);
 assert.equal(before.document.monthly_cap_usd,'125.50');
 const after=await repository.template(signal);assert.equal(after.document.monthly_cap_usd,'0.015');assert.equal(after.lock_version,5);
 assert.deepEqual(before.document.counter_rules,after.document.counter_rules);
 after.document.monthly_cap_usd='500';assert.equal((await repository.template(signal)).document.monthly_cap_usd,'0.015');
});

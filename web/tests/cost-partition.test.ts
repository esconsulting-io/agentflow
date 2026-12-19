import test from 'node:test';
import assert from 'node:assert/strict';
import {costPartitionAction,hasCostPartition,isCostAccountPooled} from '../src/lib/cost-partition.ts';
import {parseCostBudget,parseCostHost,parseCostPolicy} from '../src/lib/cost.ts';
import {costPartitionApi} from './fixtures/cost-partition-api.ts';
import {createDemoCostRepository} from '../src/lib/demo-cost-repository.ts';
import {defaultDemoContext} from '../src/lib/demo-scope-directory.ts';
test('partition actions use loaded authority while a null HQ pool defaults enabled',()=>{
 const api=costPartitionApi('XH'),host=parseCostHost(api.records.host),policy=parseCostPolicy(api.records.policy),budget=parseCostBudget(api.records.budget);
 assert.deepEqual(costPartitionAction(host,policy,budget),{label:'Disable shared pool',fields:{pool_enabled:false}});
 const account={...host,target:{provider:'fabrikam',subject_type:'account',subject_id:'cost-account-a'}};
 assert.equal(isCostAccountPooled(account,{...policy,partitionMode:'independent'},budget),true);
 assert.deepEqual(costPartitionAction(account,policy,budget).fields,{partition_mode:'independent'});
 assert.equal(hasCostPartition({...host,target:{...host.target!,subject_type:'tenant'}}),false);
});
test('partition transport patches one field and independently confirms funder without copying the pool cap',async()=>{
 const api=costPartitionApi(),before=structuredClone(api.records.policy),repository=createDemoCostRepository(defaultDemoContext,async(input,init)=>{
  const result=await api.fetch(new URL(String(input),'https://preview.invalid'),init?.method??'GET',init?.body?JSON.parse(String(init.body)):null);
  return Response.json(result.json,{status:result.status});
 });
 const signal=new AbortController().signal;
 await repository.setPartition({expected_lock_version:before.lockVersion,fields:{partition_mode:'independent'}},signal);
 const policy=await repository.policy(signal),budget=await repository.budget(signal);
 assert.equal(policy.monthlyBudgetUsd,25.5);assert.equal(policy.poolEnabled,before.poolEnabled);assert.equal(budget.primary_budget.subject.subject_type,'account');assert.equal(budget.primary_budget.effective_cap_usd,25.5);
 await repository.setPartition({expected_lock_version:policy.lockVersion,fields:{partition_mode:'inherit'}},signal);
 assert.equal((await repository.policy(signal)).monthlyBudgetUsd,25.5);assert.equal((await repository.budget(signal)).primary_budget.effective_cap_usd,125.5);
 await assert.rejects(()=>repository.setPartition({expected_lock_version:policy.lockVersion,fields:{partition_mode:'independent'}},signal),/Partition changed/);
});

import test from 'node:test';
import assert from 'node:assert/strict';
import {parseCostCap,costExactMoney,canEditCostCap} from '../src/lib/cost-budget.ts';
import {createCostMutation,CostMutationError} from '../src/lib/cost-mutations.ts';
import {createCostRead} from '../src/lib/cost-requests.ts';
import {parseCostBudget,parseCostHost} from '../src/lib/cost.ts';
import {costApi,costDeferred} from './fixtures/cost-api.ts';

test('Cost cap validation preserves valid sub-cent precision and distinguishes a blank override',()=>{
 for(const text of ['0','-1','0.009','Infinity','NaN','not money'])assert.equal(parseCostCap(text).ok,false,text);
 assert.deepEqual(parseCostCap('  '),{ok:true,value:null});assert.deepEqual(parseCostCap('0.01'),{ok:true,value:.01});assert.deepEqual(parseCostCap('0.015'),{ok:true,value:.015});assert.deepEqual(parseCostCap('1000000000.125'),{ok:true,value:1000000000.125});
 assert.equal(costExactMoney(.001,'0.001'),'0.001 USD');assert.equal(costExactMoney(0,'0.001'),'0.001 USD');assert.throws(()=>parseCostBudget({}));assert.equal(costExactMoney(0,'0'),'$0.00');assert.equal(costExactMoney(null),'—');const inherited=costApi();inherited.records.budget.monthly_budget_usd=null;assert.equal(parseCostBudget(inherited.records.budget).monthly_budget_usd,null);
});
test('Cost cap writes require the accepted owner, explicit permission and matching capability',()=>{
 const api=costApi('XP'),budget=parseCostBudget(api.records.budget),host=parseCostHost({...api.records.host,canManageBudget:true,target:{provider:'fabrikam',subject_type:'account',subject_id:'cost-account-a'}}),policy={lockVersion:4,monthlyBudgetUsd:null,partitionMode:null,poolEnabled:null};
 assert.equal(canEditCostCap(host,budget,policy),false);host.target={provider:'fabrikam',subject_type:'hq_pool',subject_id:'cost-hq-a'};assert.equal(canEditCostCap(host,budget,policy),true);
 host.canManageBudget=false;assert.equal(canEditCostCap(host,budget,policy),false);host.canManageBudget=true;host.capabilities=host.capabilities.filter(x=>x!=='setScopedCap');assert.equal(canEditCostCap(host,budget,policy),false);
});
test('a lost Cost write response blocks another write until an independent check reads server state',async()=>{
 const operation=createCostMutation<{cap:number}>();let writes=0,server=40;
 const read=async()=>({cap:server});const result=await operation.run(async()=>{writes++;server=71;throw new Error('Lost response');},read);
 assert.equal(result,null);assert.equal(operation.phase.value,'unknown');assert.equal(operation.acknowledged.value,false);
 await operation.run(async()=>{writes++;},read);assert.equal(writes,1);
 const checked=await operation.check();assert.deepEqual(checked,{cap:71});assert.equal(operation.phase.value,'confirmed');assert.equal(writes,1);
});
test('accepted Cost writes remain unconfirmed when readback fails and later accept fresh normalized state',async()=>{
 const operation=createCostMutation<{cap:number}>();let server=40,reads=0;
 const read=async()=>{if(++reads===1)throw new Error('Readback503');return {cap:server};};
 await operation.run(async()=>{server=77.5;},read);assert.equal(operation.phase.value,'unknown');assert.equal(operation.acknowledged.value,true);
 assert.deepEqual(await operation.check(),{cap:77.5});assert.equal(operation.error.value,null);
});
test('Cost conflict recovery reads the current revision before it allows another write',async()=>{
 const operation=createCostMutation<{version:number}>();let writes=0;
 await operation.run(async()=>{writes++;throw new CostMutationError('conflict','Stale lock');},async()=>({version:4}));
 assert.equal(operation.phase.value,'conflict');await operation.run(async()=>{writes++;},async()=>({version:5}));assert.equal(writes,1);
 assert.deepEqual(await operation.reconcile(async()=>({version:6})),{version:6});assert.equal(operation.phase.value,'reconciled');
 assert.deepEqual(await operation.run(async()=>{writes++;},async()=>({version:7})),{version:7});assert.equal(writes,2);
});
test('a definitely rejected Cost write retains a retryable error without confirming the rejected value',async()=>{
 const operation=createCostMutation<number>();let reads=0;
 await operation.run(async()=>{throw new CostMutationError('rejected','Rejected');},async()=>{reads++;return 90;});
 assert.equal(operation.phase.value,'rejected');assert.equal(operation.error.value,'Rejected');assert.equal(reads,0);assert.equal(operation.result.value,null);
 assert.equal(await operation.run(async()=>{},async()=>91),91);assert.equal(operation.error.value,null);
});
test('an old Cost write finally cannot unlock or publish into the next operation owner',async()=>{
 const operation=createCostMutation<number>(),firstGate=costDeferred(),secondGate=costDeferred();
 const first=operation.run(async()=>firstGate.promise,async()=>1);operation.reset();
 const second=operation.run(async()=>secondGate.promise,async()=>7);firstGate.resolve();await first;
 assert.equal(operation.phase.value,'writing');assert.equal(operation.result.value,null);secondGate.resolve();await second;
 assert.equal(operation.phase.value,'confirmed');assert.equal(operation.result.value,7);
});
test('adopting confirmed Cost readback invalidates an older pending read',async()=>{
 const read=createCostRead<number>(),gate=costDeferred(),pending=read.load(async()=>{await gate.promise;return 40;});
 read.accept(71);gate.resolve();await pending;assert.equal(read.data.value,71);assert.equal(read.status.value,'ready');assert.equal(read.error.value,null);
});

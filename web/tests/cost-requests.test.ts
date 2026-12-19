import test from 'node:test';
import assert from 'node:assert/strict';
import {createCostRead} from '../src/lib/cost-requests.ts';
import {costAuthorityKey,costOwnerOperations,costSessionKey,clearSettledCostFeedback} from '../src/lib/cost-operations.ts';
import {CostMutationError} from '../src/lib/cost-mutations.ts';
import {createDemoCostRepository} from '../src/lib/demo-cost-repository.ts';
import {costReportingApi} from './fixtures/cost-reporting-api.ts';
import {parseCostHost} from '../src/lib/cost.ts';
import {defaultDemoContext} from '../src/lib/demo-scope-directory.ts';
import {costDeferred} from './fixtures/cost-api.ts';
test('a retained Cost refresh keeps accepted data until replacement and clears it if the refresh fails',async()=>{
 const read=createCostRead<number>(),gate=costDeferred();read.accept(18);
 const pending=read.load(async()=>{await gate.promise;return 45;},{retainData:true});
 assert.equal(read.status.value,'loading');assert.equal(read.data.value,18);
 gate.resolve();await pending;assert.equal(read.status.value,'ready');assert.equal(read.data.value,45);
 await read.load(async()=>{throw new Error('Current range failed');},{retainData:true});
 assert.equal(read.status.value,'error');assert.equal(read.data.value,null);assert.equal(read.error.value,'Current range failed');
});
test('a late Cost read error and finally cannot retire the current pending controller',async()=>{
 const read=createCostRead<number>(),old=costDeferred(),current=costDeferred();let currentSignal:AbortSignal|null=null;
 const first=read.load(async()=>{await old.promise;throw new Error('Old owner error');});
 const second=read.load(async signal=>{currentSignal=signal;await current.promise;return 22;});
 old.resolve();await first;assert.equal(read.status.value,'loading');assert.equal(read.error.value,null);assert.equal(currentSignal!.aborted,false);
 current.resolve();await second;assert.equal(read.data.value,22);assert.equal(read.status.value,'ready');
});
test('Cost operation ownership survives a view detach while a new authority remains independent',async()=>{
 const key='unit-original-owner',owner=costOwnerOperations(key),gate=costDeferred();
 const pending=owner.capMutation.run(async()=>{await gate.promise;throw new CostMutationError('unknown','Lost response');},async()=>({budget:{} as never,policy:null,explicit:71}));
 const reentered=costOwnerOperations(key),newAuthority=costOwnerOperations('unit-next-authority');
 assert.equal(reentered,owner);assert.equal(reentered.capMutation.phase.value,'writing');assert.equal(newAuthority.capMutation.phase.value,'idle');
 clearSettledCostFeedback(reentered);assert.equal(reentered.capMutation.phase.value,'writing');
 gate.resolve();await pending;clearSettledCostFeedback(reentered);assert.equal(reentered.capMutation.phase.value,'unknown');
 await reentered.capMutation.check();assert.equal(reentered.capMutation.result.value!.explicit,71);assert.equal(newAuthority.capMutation.phase.value,'idle');
});
test('Cost client and host namespaces distinguish ancestry, tenant and authorization identity without labels',()=>{
 const client={},otherClient={},session=costSessionKey(client),context=structuredClone(defaultDemoContext),host=parseCostHost(costReportingApi().records.host);
 assert.equal(costSessionKey(client),session);assert.notEqual(costSessionKey(otherClient),session);
 const repository=createDemoCostRepository(context,fetch,session),differentClient=createDemoCostRepository(context,fetch,costSessionKey(otherClient));assert.notEqual(repository.key,differentClient.key);
 context.path!.path[0].scope_id='different-ancestor';assert.notEqual(repository.key,createDemoCostRepository(context,fetch,session).key);
 const identity=costAuthorityKey(host);assert.notEqual(identity,costAuthorityKey({...host,tenantId:'other-tenant'}));assert.notEqual(identity,costAuthorityKey({...host,authEpoch:host.authEpoch+1}));
 assert.equal(identity,costAuthorityKey({...host,canManageBudget:false}));
 for(const update of [{tenantId:' '},{authEpoch:-1},{authEpoch:1.5}])assert.throws(()=>parseCostHost({...host,...update}));
});

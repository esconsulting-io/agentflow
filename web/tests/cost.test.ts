import test from 'node:test';
import assert from 'node:assert/strict';
import {costContextKey,parseCostHost,parseCostSummary,reportingDays} from '../src/lib/cost.ts';
import {createCostRead} from '../src/lib/cost-requests.ts';
import {costApi,costDeferred} from './fixtures/cost-api.ts';
import {defaultDemoContext} from '../src/lib/demo-scope-directory.ts';

test('Cost read identity retains full ancestry even when the leaf is unchanged',()=>{
 const other=structuredClone(defaultDemoContext);other.path!.path[0].scope_id='another-product';
 assert.notEqual(costContextKey(defaultDemoContext),costContextKey(other));
 assert.deepEqual(['7d','30d','90d','all'].map(x=>reportingDays(x as '7d'|'30d'|'90d'|'all')),[7,30,90,365]);
});
test('Cost parsers reject uncertain permission and retain valid totals without daily rows',()=>{
 const api=costApi();assert.throws(()=>parseCostHost({...api.records.host,canManageTenant:'yes'}));
 const value=parseCostSummary({...api.records.summary,by_day:undefined});
 assert.equal(value.totals.cost_usd,84.125);assert.deepEqual(value.by_day,[]);
});
test('a stale Cost read error cannot replace a newer accepted resource',async()=>{
 const resource=createCostRead<number>(),gate=costDeferred();
 const first=resource.load(async()=>{await gate.promise;throw new Error('old context');});
 await resource.load(async()=>7);gate.resolve();await first;
 assert.equal(resource.data.value,7);assert.equal(resource.status.value,'ready');assert.equal(resource.error.value,null);
});
test('revoking a Cost read capability aborts its pending result without manufacturing zero',async()=>{
 const resource=createCostRead<number>(),gate=costDeferred();
 const pending=resource.load(async()=>{await gate.promise;return 0;});resource.unavailable();gate.resolve();await pending;
 assert.equal(resource.status.value,'unavailable');assert.equal(resource.data.value,null);assert.equal(resource.error.value,null);
});

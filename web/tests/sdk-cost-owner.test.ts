import test from 'node:test';
import assert from 'node:assert/strict';
import {createSdkCostOwnerRepository} from '../src/lib/sdk-cost-owner-repository.ts';
import {CostMutationError,createCostMutation} from '../src/lib/cost-mutations.ts';
import {costTemplateUpdate} from '../src/lib/cost-template.ts';
import {sdkCostApi} from './fixtures/sdk-cost-api.ts';
import type {CostFixtureBase} from './fixtures/cost-api';
function setup(base:CostFixtureBase='P'){
 const wire=sdkCostApi(base),repository=createSdkCostOwnerRepository({context:wire.context,host:wire.host,sessionKey:'synthetic-cost-client',readHost:wire.readHost,run:wire.run});return {wire,repository};
}
const signal=()=>new AbortController().signal;

test('Cost SDK owner reads selected historical ranges, saved caps, diagnostics and user detail through actual resources',async()=>{
 const {wire,repository}=setup();const summary=await repository.summary('90d',signal());assert.equal(summary.range,'90d');assert.equal(summary.totals.cost_usd,84.125);
 assert.equal((await repository.budget(signal())).monthly_budget_usd,40);
 assert.equal((await repository.enforcement(signal())).tenant_name,wire.host.tenantId);
 assert.equal((await repository.userDetail('cost-user-2','7d',signal())).user_id,'cost-user-2');
 assert.equal(wire.calls.some(call=>call.path.startsWith('/demo/')),false);assert.deepEqual(Object.keys(wire.original.transport.extra_headers),[]);
});
test('Cost SDK tenant writes exact nullable intent and confirms it from independent fresh wire state',async()=>{
 const {wire,repository}=setup();const first=await repository.budget(signal());
 await repository.setCap({kind:'tenant',value:17.015},signal());assert.equal(first.monthly_budget_usd,40);
 assert.equal((await repository.budget(signal())).monthly_budget_usd,17.015);
 assert.deepEqual(wire.calls.find(call=>call.method==='PUT')!.body,{tenant_cap_usd:17.015});
 await repository.setCap({kind:'tenant',value:null},signal());assert.equal((await repository.budget(signal())).monthly_budget_usd,null);
 assert.equal(wire.api.writes.length,2);assert.equal(wire.calls.some(call=>call.path.endsWith('/prepare')),false);
});
test('Cost SDK scoped override uses saved lock and full canonical ancestry while retaining unrelated policy fields',async()=>{
 const {wire,repository}=setup('XI');const policy=await repository.policy(signal());
 await repository.setCap({kind:'scoped',value:17.015,expectedLockVersion:policy.lockVersion},signal());
 const saved=await repository.policy(signal());assert.equal(saved.monthlyBudgetUsd,17.015);assert.equal(saved.lockVersion,policy.lockVersion+1);
 const patch=wire.calls.find(call=>call.method==='PATCH')!;
 assert.deepEqual(patch.body,{provider_id:'fabrikam',scope_type:'account',scope_id:'cost-account-b',expected_lock_version:policy.lockVersion,fields:{monthly_budget_usd:17.015},path:wire.context.path!.path});
 assert.equal(patch.headers.get('x-agentflow-scope-id'),'cost-account-b');assert.deepEqual(JSON.parse(patch.headers.get('x-agentflow-scope-path')!),[{provider:'fabrikam',scopeType:'product',scopeId:'cost-product'},{provider:'fabrikam',scopeType:'hq_pool',scopeId:'cost-hq-a'},{provider:'fabrikam',scopeType:'account',scopeId:'cost-account-b'}]);
 assert.deepEqual(wire.policy().override.override_document.appearance,{keep:'unrelated'});
 await assert.rejects(repository.setCap({kind:'scoped',value:21,expectedLockVersion:policy.lockVersion},signal()),(error:unknown)=>error instanceof CostMutationError&&error.outcome==='conflict');
});
test('Cost SDK account partition saves only ownership intent and preserves dormant explicit cap',async()=>{
 const {wire,repository}=setup('XI');const initial=await repository.policy(signal());
 await repository.setPartition({expected_lock_version:initial.lockVersion,fields:{partition_mode:'inherit'}},signal());
 assert.equal((await repository.budget(signal())).primary_budget.subject.subject_type,'hq_pool');assert.equal((await repository.policy(signal())).monthlyBudgetUsd,25.5);
 assert.deepEqual(wire.calls.find(call=>call.method==='PATCH')!.body.fields,{partition_mode:'inherit'});
 const pooled=await repository.policy(signal());await repository.setPartition({expected_lock_version:pooled.lockVersion,fields:{partition_mode:'independent'}},signal());
 assert.equal((await repository.budget(signal())).primary_budget.effective_cap_usd,25.5);assert.equal(wire.api.partitionWrites.length,2);
});
test('Cost SDK account template retains complete saved document and lock before independent readback',async()=>{
 const {wire,repository}=setup('XT'),loaded=await repository.template(signal());
 await repository.setTemplate(costTemplateUpdate(loaded,'171.015'),signal());
 const saved=await repository.template(signal());assert.equal(loaded.document.monthly_cap_usd,'125.50');assert.equal(saved.document.monthly_cap_usd,'171.015');assert.deepEqual(saved.document.counter_rules,loaded.document.counter_rules);assert.equal(saved.lock_version,loaded.lock_version+1);
 const write=wire.calls.find(call=>call.method==='PUT')!;assert.deepEqual(write.body,{expected_lock_version:loaded.lock_version,document:{...loaded.document,monthly_cap_usd:'171.015'}});
});
test('Cost SDK user query preserves inheritance and rejects unknown metadata or revoked row eligibility before writes',async()=>{
 const {wire,repository}=setup();const before=await repository.userBudget('cost-user-1',signal());
 await repository.setUserCap('cost-user-1',12.015,signal());assert.equal((await repository.userBudget('cost-user-1',signal())).monthly_budget_usd,12.015);assert.equal(before.monthly_budget_usd,20);
 await repository.setUserCap('cost-user-1',null,signal());assert.equal((await repository.userBudget('cost-user-1',signal())).monthly_budget_usd,null);
 const writes=wire.api.userWrites.length;wire.api.users.get('cost-user-1')!.can_update=false;
 await assert.rejects(repository.setUserCap('cost-user-1',8,signal()),(e:unknown)=>e instanceof CostMutationError&&e.outcome==='rejected');assert.equal(wire.api.userWrites.length,writes);
 wire.control.emptyUserQuery=true;await assert.rejects(repository.userBudget('cost-user-1',signal()),/could not be verified/);
 wire.control.emptyUserQuery=false;wire.control.omitExplicit=true;await assert.rejects(repository.userBudget('cost-user-2',signal()));
 await assert.rejects(repository.setUserCap('cost-user-2',8,signal()));assert.equal(wire.api.userWrites.length,writes);
});
test('Cost SDK user eligibility read failure is a definite unsent update and preserves financial state for a deliberate retry',async()=>{
 const {wire,repository}=setup();wire.failures.set('POST /api/v1/admin/budget/users/query',503);
 await assert.rejects(repository.setUserCap('cost-user-1',17.015,signal()),(reason:unknown)=>reason instanceof CostMutationError&&reason.outcome==='rejected');
 assert.equal(wire.calls.some(call=>call.path==='/api/v1/admin/budget/users'&&call.method==='PUT'),false);assert.equal(wire.api.userWrites.length,0);assert.equal(wire.api.users.get('cost-user-1')!.monthly_budget_usd,20);
 wire.failures.clear();await repository.setUserCap('cost-user-1',17.015,signal());assert.equal(wire.api.userWrites.length,1);assert.equal((await repository.userBudget('cost-user-1',signal())).monthly_budget_usd,17.015);
});
test('Cost SDK permission loss, authority change or scope mismatch cannot send an update to another owner',async()=>{
 for(const change of ['permission','identity','host-error','capability']as const){
  const {wire,repository}=setup();if(change==='permission')wire.host.canManageTenant=false;if(change==='identity')wire.host.tenantId='other-tenant';if(change==='host-error')wire.control.hostFailure=true;if(change==='capability')wire.host.capabilities=wire.host.capabilities.filter(value=>value!=='setTenantCap');
  await assert.rejects(repository.setCap({kind:'tenant',value:17},signal()),(e:unknown)=>e instanceof CostMutationError&&e.outcome==='rejected');assert.equal(wire.calls.some(call=>call.method==='PUT'),false);
 }
 const {wire,repository}=setup('XI');wire.control.wrongScope=true;await assert.rejects(repository.summary('30d',signal()),/another scope/);assert.equal(wire.calls.length,0);
 wire.control.wrongScope=false;wire.control.wrongAncestry=true;await assert.rejects(repository.summary('30d',signal()),/ancestry changed/);assert.equal(wire.calls.length,0);
 assert.throws(()=>createSdkCostOwnerRepository({context:wire.context,host:{...wire.host,target:{...wire.host.target!,subject_id:'other-account'}},sessionKey:'same-session',readHost:wire.readHost,run:wire.run}),/another scope/);assert.equal(wire.calls.length,0);
});
test('Cost SDK maps definite rejection and conflict separately from uncertain writes without automatic replay',async()=>{
 for(const [status,outcome]of [[401,'rejected'],[403,'rejected'],[409,'conflict'],[422,'rejected'],[503,'unknown']]as const){
  const {wire,repository}=setup();wire.failures.set('PUT /api/v1/admin/budget',status);
  await assert.rejects(repository.setCap({kind:'tenant',value:17},signal()),(e:unknown)=>e instanceof CostMutationError&&e.outcome===outcome);
  assert.equal(wire.calls.filter(call=>call.method==='PUT').length,1);
 }
 const {wire,repository}=setup();wire.api.control.loseResponse=true;const mutation=createCostMutation<number|null>();
 await mutation.run(signal=>repository.setCap({kind:'tenant',value:17.015},signal),async signal=>(await repository.budget(signal)).monthly_budget_usd as number|null);assert.equal(mutation.phase.value,'unknown');assert.equal(wire.api.writes.length,1);
 await mutation.check();assert.equal(mutation.phase.value,'confirmed');assert.equal(mutation.result.value,17.015);assert.equal(wire.api.writes.length,1);
});
test('Cost SDK reporting validates requested bounds and keeps explicit unavailable-authority accounting distinct',async()=>{
 const {wire,repository}=setup('XI');for(const days of [7,30,90,365]){const report=await repository.reporting(days,signal());assert.equal(Date.parse(report.before)-Date.parse(report.since),days*86400000);}
 for(const days of [0,366,7.5])await assert.rejects(repository.reporting(days,signal()));
 wire.setTransform((path,value)=>path.endsWith('/budget/usage')?{...(value as object),primary_budget:{subject:wire.api.records.reporting.primary_budget.subject,recorded_monthly_cost_usd:10,recorded_monthly_cost_usd_exact:'10',authority_status:'not_enrolled',enforcement_error:'Synthetic authority unavailable'}}:value);
 const report=await repository.reporting(30,signal());assert.equal(report.primary_budget.effective_cap_usd,undefined);assert.equal(report.primary_budget.authority_status,'not_enrolled');assert.equal(report.rollups.length,1);
 wire.setTransform((path,value)=>path.endsWith('/budget/usage')?{...(value as object),before:'2026-01-01T00:00:00Z'}:value);await assert.rejects(repository.reporting(30,signal()),/window/);
});
test('Cost SDK raw validation refuses malformed policy, cross-user or malformed summary and respects cancellation',async()=>{
 const scoped=setup('XI');scoped.wire.setTransform((path,value)=>path.endsWith('/overrides')?{...(value as object),override:{...scoped.wire.policy().override,lock_version:undefined}}:value);await assert.rejects(scoped.repository.policy(signal()),/lock_version|revision/);
 scoped.wire.setTransform((path,value)=>{if(!path.endsWith('/overrides'))return value;const incomplete={...(value as object)} as Record<string,unknown>;delete incomplete.override;return incomplete;});await assert.rejects(scoped.repository.policy(signal()),(reason:unknown)=>reason instanceof TypeError&&/scoped config override/.test(reason.message));
 const {wire,repository}=setup();wire.setTransform((path,value)=>path.endsWith('/summary')?{...(value as object),totals:{}}:value);await assert.rejects(repository.summary('30d',signal()));
 wire.setTransform((path,value)=>path.endsWith('/user-breakdown')?{...(value as object),totals:{}}:value);await assert.rejects(repository.userDetail('cost-user-1','7d',signal()),/totals/);
 wire.setTransform((path,value)=>path.endsWith('/users/query')?{users:[{...wire.api.users.get('cost-user-1'),user_id:'other-user'}]}:value);await assert.rejects(repository.userBudget('cost-user-1',signal()),/another user/);
 const controller=new AbortController();wire.setBefore(async()=>{controller.abort();});await assert.rejects(repository.budget(controller.signal));assert.equal(wire.calls.at(-1)!.signal?.aborted,true);
});

test('Scoped caching only consults the legacy report for absent Core routes or undeclared coverage', async () => {
 const core = '/api/v1/admin/usage/cache-reports';
 const legacy = '/api/v1/standalone/cache-reports';
 const wire = sdkCostApi('N');
 const path = wire.context.path!;
 path.scope.scope_type = 'division';
 path.path[0]!.scope_type = 'division';
 path.segments[0]!.level_id = 'division';
 wire.context.provider.levels[0]!.id = 'division';
 wire.host.target!.subject_type = 'division';
 const repository = createSdkCostOwnerRepository({
  context: wire.context, host: wire.host, sessionKey: 'test', readHost: wire.readHost, run: wire.run,
 });
 const read = () => repository.scopedCaching!('7d', signal());
 const calls = () => wire.calls.splice(0).map(call => call.path);
 for (const status of [401, 403, 500, 503, 504]) {
  wire.failures.set('GET ' + core, status);
  await assert.rejects(read());
  assert.deepEqual(calls(), [core]);
 }
 wire.failures.clear();
 const empty = {
  scope: path.scope, tenant_name: wire.host.tenantId, range: '7d', covered_since: '2026-04-12',
  since: '2026-04-12', coverage_limited: true, comparison: null, by_day: [], by_day_model: [], by_model: [],
  totals: { requests: 0, input_tokens: 0, output_tokens: 0, cached_tokens: 0, cache_write_tokens: 0, reasoning_tokens: 0, embedding_requests: 0 }
 };
 for (const reason of ['future', 'incompatible', 'undeclared']) {
  wire.setTransform(url => url === core ? {status: 'not_recorded', reason, covered_since: reason === 'undeclared' ? null : '2026-04-12'} : empty);
  const result = await read();
  if (reason === 'undeclared') {
   assert.ok(result && 'caching' in result && result.caching.empty);
   assert.deepEqual(calls(), [core, legacy]);
  } else {
   assert.equal(result, null);
   assert.deepEqual(calls(), [core]);
  }
 }
 wire.setTransform(() => empty);
 await read();
 assert.deepEqual(calls(), [core]);
 wire.failures.set('GET ' + core, 404);
 await read();
 assert.deepEqual(calls(), [core, legacy]);
 wire.failures.set('GET ' + legacy, 404);
 assert.deepEqual(await read(), { status: 'tenant-required' });
 assert.deepEqual(calls(), [core, legacy]);
});

test('A scoped summary is only available as a fallback after absent or undeclared Core coverage', async () => {
 const core = '/api/v1/admin/usage/cache-reports';
 const { wire, repository } = setup('XI');
 const read = () => repository.scopedCaching!('7d', signal());
 for (const status of [401, 403, 500, 503, 504]) {
  wire.failures.set('GET ' + core, status);
  await assert.rejects(read());
  assert.deepEqual(wire.calls.splice(0).map(call => call.path), [core]);
 }
 wire.failures.clear();
 wire.setTransform(() => ({status: 'not_recorded', reason: 'incompatible', covered_since: '2026-04-12'}));
 assert.equal(await read(), null);
 assert.deepEqual(wire.calls.map(call => call.path), [core]);
});

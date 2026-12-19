import test from 'node:test';
import assert from 'node:assert/strict';
import {createSdkCostRepository,retireSdkCostSession} from '../src/lib/sdk-cost-repository.ts';
import {costOwnerOperations,costSessionKey} from '../src/lib/cost-operations.ts';
import {CostMutationError} from '../src/lib/cost-mutations.ts';
import {sdkCostApi} from './fixtures/sdk-cost-api.ts';
import type {CostFixtureBase} from './fixtures/cost-api';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {reactive} from 'vue';
const signal=()=>new AbortController().signal;
function setup(base:CostFixtureBase='P'){
 const wire=sdkCostApi(base),options={client:wire.original,context:wire.context,fetch:wire.fetcher};
 const repository=createSdkCostRepository(options);
 return {wire,repository,options};
}
const deferred=()=>{let resolve!:()=>void;const promise=new Promise<void>(done=>{resolve=done;});return {promise,resolve};};
test('Cost SDK session accepts the Vue picker context and retains immutable canonical identity after selection',async()=>{
 const {wire,options}=setup(),selected=reactive(structuredClone(wire.context)),repository=createSdkCostRepository({...options,context:selected});selected.provider.provider_id='changed-client-draft';
 const host=await repository.host(signal());assert.equal(host.canManageTenant,true);assert.equal((await repository.forHost!(host).budget(signal())).monthly_budget_usd,40);
});

test('Cost SDK session requires server identity, tenant-admin permission and exact accepted context before domain reads',async()=>{
 const {wire,repository}=setup('XI');await assert.rejects(repository.budget(signal()),/Verify/);assert.equal(wire.calls.length,0);
 const host=await repository.host(signal());assert.equal(host.state,'ready');assert.equal(host.canManageTenant,true);assert.equal(host.tenantId,'cost-tenant-a');assert.equal(host.target?.subject_id,'cost-account-b');
 const owner=repository.forHost!(host);assert.notEqual(owner,repository);assert.equal(owner,repository.forHost!(host));assert.equal((await owner.policy(signal())).monthlyBudgetUsd,25.5);
 assert.equal(repository.forHost!({...host}),repository);assert.equal(wire.calls.some(call=>call.path.includes('/prepare')),false);
 wire.setTransform((path,value)=>path==='/api/v1/settings'?{settings:{},user_id:'sdk-cost-user-a'}:value);assert.equal((await repository.host(signal())).state,'verification-error');
});
test('Cost SDK session refuses identity-only authority, unresolved provider and changed canonical ancestry',async()=>{
 for(const reason of ['admin','provider','ancestry']as const){
  const {wire,repository}=setup('XI');
  if(reason==='admin')wire.identities.get('cost-owner-a')!.admin=false;
  if(reason==='provider')wire.setTransform((path,value)=>path.endsWith('/providers')?{providers:[]}:value);
  if(reason==='ancestry')wire.setTransform((path,value)=>{if(!path.endsWith('/path'))return value;const changed=structuredClone(wire.context.path!);changed.path[0]!.scope_id='different-product';return changed;});
  const host=await repository.host(signal());assert.equal(host.canManageTenant,reason==='admin'?false:null);assert.equal(host.capabilities.length,0);assert.equal(repository.forHost!(host),repository);
  assert.equal(wire.calls.some(call=>call.path.includes('/budget')||call.path.includes('/usage/')),false);
 }
});
test('Cost SDK session freezes one credential across a write and prevents old owners reading or writing another tenant',async()=>{
 const {wire,repository}=setup(),a=await repository.host(signal()),ownerA=repository.forHost!(a);
 let settings=0;wire.setBefore(async path=>{if(path==='/api/v1/settings'&&++settings===2)wire.control.token='cost-owner-b';});
 await ownerA.setCap({kind:'tenant',value:17.015},signal());assert.equal(wire.api.records.budget.monthly_budget_usd,17.015);assert.equal(wire.otherApi.records.budget.monthly_budget_usd,777.015);
 assert.equal(wire.calls.find(call=>call.method==='PUT')!.headers.get('authorization'),'Bearer cost-owner-a');
 const dataCalls=wire.calls.filter(call=>call.path==='/api/v1/admin/budget').length;
 await assert.rejects(ownerA.budget(signal()),/another authenticated owner/);assert.equal(wire.calls.filter(call=>call.path==='/api/v1/admin/budget').length,dataCalls);
 await assert.rejects(ownerA.setCap({kind:'tenant',value:18},signal()),(reason:unknown)=>reason instanceof CostMutationError&&reason.outcome==='rejected');assert.equal(wire.api.writes.length,1);
 const b=await repository.host(signal()),ownerB=repository.forHost!(b);assert.equal(b.tenantId,'cost-tenant-b');assert.notEqual(b.authEpoch,a.authEpoch);assert.equal((await ownerB.budget(signal())).monthly_budget_usd,777.015);
 wire.control.token='cost-owner-a';assert.equal((await repository.host(signal())).authEpoch,a.authEpoch);
});
test('Cost SDK session partitions same-tenant principals consistently across context repository recreation',async()=>{
 const {wire,repository,options}=setup(),a=await repository.host(signal());
 wire.identities.set('same-tenant-other-user',{tenantId:'cost-tenant-a',userId:'another-user',admin:true});wire.control.token='same-tenant-other-user';
 const recreated=createSdkCostRepository(options),b=await recreated.host(signal());assert.notEqual(b.authEpoch,a.authEpoch);assert.notEqual(recreated.forHost!(b).key,repository.forHost!(a).key);
 wire.control.token='cost-owner-a';const back=await recreated.host(signal());assert.equal(back.authEpoch,a.authEpoch);assert.equal(recreated.forHost!(back).key,repository.forHost!(a).key);
});
test('Cost SDK session freezes the server-validated standalone tenant header along with one human credential',async()=>{
 const {wire,repository}=setup();wire.original.transport.extra_headers['x-agentflow-tenant']='cost-tenant-a';const a=await repository.host(signal()),ownerA=repository.forHost!(a);
 wire.setBefore(async(path,method)=>{if(path==='/api/v1/admin/budget'&&method==='PUT')wire.original.transport.extra_headers['x-agentflow-tenant']='cost-tenant-b';});
 await ownerA.setCap({kind:'tenant',value:17.015},signal());assert.equal(wire.api.records.budget.monthly_budget_usd,17.015);assert.equal(wire.otherApi.records.budget.monthly_budget_usd,777.015);
 const write=wire.calls.find(call=>call.method==='PUT')!;assert.equal(write.headers.get('x-agentflow-tenant'),'cost-tenant-a');assert.equal(write.headers.get('authorization'),'Bearer cost-owner-a');
 await assert.rejects(ownerA.budget(signal()),/another authenticated owner/);const b=await repository.host(signal());assert.equal(b.tenantId,'cost-tenant-b');assert.notEqual(a.authEpoch,b.authEpoch);assert.equal((await repository.forHost!(b).budget(signal())).monthly_budget_usd,777.015);
 wire.original.transport.extra_headers['x-agentflow-tenant']='ungranted-tenant';const calls=wire.calls.filter(call=>call.path.endsWith('/budget')).length;assert.equal((await repository.host(signal())).state,'verification-error');assert.equal(wire.calls.filter(call=>call.path.endsWith('/budget')).length,calls);
});
test('Cost SDK session rejects a settings identity that disagrees with the selected standalone tenant before hydration',async()=>{
 const {wire,repository}=setup();wire.original.transport.extra_headers['x-agentflow-tenant']='cost-tenant-a';const host=await repository.host(signal()),owner=repository.forHost!(host),updates:Array<typeof host>=[];repository.subscribeHost!(next=>updates.push(next));
 wire.setTransform((path,value)=>path==='/api/v1/settings'?{...(value as object),tenant_name:'cost-tenant-b'}:value);
 await assert.rejects(owner.budget(signal()),/did not match/);assert.equal(wire.calls.some(call=>call.path==='/api/v1/admin/budget'),false);assert.equal(updates.at(-1)!.state,'verification-error');
 assert.equal((await repository.host(signal())).state,'verification-error');assert.equal(wire.api.writes.length,0);assert.equal(wire.otherApi.writes.length,0);
});
test('Cost SDK session retains one uncertain operation across new A/B tenant clients and retires them together at sign-out',async()=>{
 const {wire}=setup(),selected=(tenant:string)=>createSdkCostRepository({client:fixtureSession({endpoint:wire.original.endpoint,strategy:wire.original.auth,extra_headers:{'x-agentflow-tenant':tenant} }),session:wire.original,context:wire.context,fetch:wire.fetcher});
 const a=selected('cost-tenant-a'),hostA=await a.host(signal()),ownerA=a.forHost!(hostA),session=costSessionKey(wire.original),store=costOwnerOperations(ownerA.key,session);
 wire.api.control.loseResponse=true;await store.capMutation.run(s=>ownerA.setCap({kind:'tenant',value:17.015},s),async s=>({budget:await ownerA.budget(s),policy:null,explicit:17.015}));assert.equal(store.capMutation.phase.value,'unknown');
 const b=selected('cost-tenant-b'),hostB=await b.host(signal()),ownerB=b.forHost!(hostB);assert.notEqual(ownerA.key,ownerB.key);assert.equal((await ownerB.budget(signal())).monthly_budget_usd,777.015);
 const returned=selected('cost-tenant-a'),returnedHost=await returned.host(signal()),returnedOwner=returned.forHost!(returnedHost);assert.equal(returnedHost.authEpoch,hostA.authEpoch);assert.equal(returnedOwner.key,ownerA.key);assert.equal(costOwnerOperations(returnedOwner.key,session),store);assert.equal(store.capMutation.phase.value,'unknown');
 await store.capMutation.check();assert.equal(store.capMutation.phase.value,'confirmed');assert.equal(store.capMutation.result.value!.budget.monthly_budget_usd,17.015);assert.equal(wire.api.writes.length,1);assert.equal(wire.otherApi.writes.length,0);
 retireSdkCostSession(wire.original);const calls=wire.calls.length;await assert.rejects(ownerA.budget(signal()),/session ended/);await assert.rejects(ownerB.budget(signal()),/session ended/);await assert.rejects(returnedOwner.budget(signal()),/session ended/);assert.equal(wire.calls.length,calls);assert.notEqual(costOwnerOperations(returnedOwner.key,session),store);
});
test('Cost SDK session does not replay a 401 write and distinguishes resource rejection from global admin revocation',async()=>{
 const {wire,repository}=setup(),host=await repository.host(signal()),owner=repository.forHost!(host),updates:unknown[]=[];repository.subscribeHost!(next=>updates.push(next));
 wire.failures.set('PUT /api/v1/admin/budget',401);await assert.rejects(owner.setCap({kind:'tenant',value:17},signal()),(reason:unknown)=>reason instanceof CostMutationError&&reason.outcome==='rejected');assert.equal(wire.calls.filter(call=>call.method==='PUT').length,1);assert.equal((updates.at(-1) as typeof host).state,'verification-error');
 wire.failures.clear();const restored=repository.forHost!(await repository.host(signal()));updates.length=0;
 wire.failures.set('GET /api/v1/admin/budget',403);await assert.rejects(restored.budget(signal()));assert.equal(updates.length,0);
 wire.failures.clear();wire.identities.get('cost-owner-a')!.admin=false;await assert.rejects(restored.budget(signal()));assert.equal((updates.at(-1) as typeof host).canManageTenant,false);
});
test('Cost SDK session uses signed-principal hints only as identity partitions after actual server acceptance',async()=>{
 const {wire,options}=setup();const token='header.'+btoa(JSON.stringify({iss:'https://fixture.invalid/',sub:'fixture-shared-human',org_id:'org-fixture',permissions:['agentflow:admin']}))+'.signature';
 wire.identities.set(token,{tenantId:'cost-tenant-a',userId:null,admin:false});wire.control.token=token;
 const repository=createSdkCostRepository(options),denied=await repository.host(signal());assert.equal(denied.state,'ready');assert.equal(denied.canManageTenant,false);
 wire.identities.get(token)!.admin=true;assert.equal((await repository.host(signal())).canManageTenant,true);
 wire.control.token='opaque-shared';wire.identities.set('opaque-shared',{tenantId:'cost-tenant-a',userId:null,admin:true});assert.equal((await repository.host(signal())).state,'verification-error');
 wire.control.token='unaccepted.'+token.split('.')[1]+'.signature';assert.equal((await repository.host(signal())).state,'verification-error');
});
test('Cost SDK session ignores late old-owner failures after a newer tenant has been accepted',async()=>{
 const {wire,repository}=setup(),a=await repository.host(signal()),owner=repository.forHost!(a),started=deferred(),release=deferred(),updates:unknown[]=[];repository.subscribeHost!(next=>updates.push(next));
 wire.failures.set('GET /api/v1/admin/budget',401);wire.setBefore(async path=>{if(path==='/api/v1/admin/budget'){started.resolve();await release.promise;}});
 const late=owner.budget(signal());const rejected=assert.rejects(late);await started.promise;
 wire.control.token='cost-owner-b';const b=await repository.host(signal());release.resolve();await rejected;assert.equal(b.tenantId,'cost-tenant-b');assert.equal(updates.length,0);
});
test('Cost SDK session rechecks the latest accepted owner before dispatching an update after asynchronous identity validation',async()=>{
 const {wire,repository}=setup(),a=await repository.host(signal()),ownerA=repository.forHost!(a),started=deferred(),release=deferred();let settings=0;
 wire.setBefore(async path=>{if(path==='/api/v1/settings'&&++settings===2){started.resolve();await release.promise;}});
 const pending=ownerA.setCap({kind:'tenant',value:17.015},signal()),rejected=assert.rejects(pending,(reason:unknown)=>reason instanceof CostMutationError&&reason.outcome==='rejected');await started.promise;
 wire.control.token='cost-owner-b';const b=await repository.host(signal());assert.equal(b.tenantId,'cost-tenant-b');release.resolve();await rejected;
 assert.equal(wire.calls.filter(call=>call.method==='PUT').length,0);assert.equal(wire.api.writes.length,0);assert.equal(wire.otherApi.writes.length,0);assert.equal((await repository.forHost!(b).budget(signal())).monthly_budget_usd,777.015);
});
test('Cost SDK session late host success cannot replace newer accepted facts used by permission notifications',async()=>{
 const {wire,repository}=setup(),started=deferred(),release=deferred();let settings=0;
 wire.setBefore(async path=>{if(path==='/api/v1/settings'&&++settings===1){started.resolve();await release.promise;}});
 const old=repository.host(signal());await started.promise;wire.control.token='cost-owner-b';const b=await repository.host(signal());release.resolve();assert.equal((await old).tenantId,'cost-tenant-a');
 const updates:Array<typeof b>=[];repository.subscribeHost!(host=>updates.push(host));wire.failures.set('GET /api/v1/admin/budget',401);await assert.rejects(repository.forHost!(b).budget(signal()));assert.equal(updates.length,1);assert.equal(updates[0]!.tenantId,'cost-tenant-b');assert.equal(updates[0]!.authEpoch,b.authEpoch);assert.equal(updates[0]!.state,'verification-error');
});
test('Cost SDK session retirement keeps a possibly committed write unknown, removes UI memory and stops future requests',async()=>{
 const {wire,repository}=setup(),host=await repository.host(signal()),owner=repository.forHost!(host),started=deferred(),release=deferred();
 const session=costSessionKey(wire.original),memory=costOwnerOperations(owner.key,session);
 wire.setBefore(async(path,method)=>{if(path==='/api/v1/admin/budget'&&method==='PUT'){started.resolve();await release.promise;}});
 const pending=owner.setCap({kind:'tenant',value:17.015},signal());const outcome=assert.rejects(pending,(reason:unknown)=>reason instanceof CostMutationError&&reason.outcome==='unknown');await started.promise;retireSdkCostSession(wire.original);release.resolve();await outcome;
 assert.equal(wire.api.records.budget.monthly_budget_usd,17.015);assert.equal(wire.api.writes.length,1);assert.notEqual(costOwnerOperations(owner.key,session),memory);
 const calls=wire.calls.length;await assert.rejects(owner.budget(signal()),/session ended/);await assert.rejects(owner.setCap({kind:'tenant',value:18},signal()));assert.equal(wire.calls.length,calls);assert.equal((await repository.host(signal())).state,'verification-error');
});
test('Cost SDK session cancellation before authorization cannot mount an accepted owner',async()=>{
 const {wire,repository}=setup(),controller=new AbortController();wire.setBefore(async path=>{if(path==='/api/v1/settings')controller.abort();});await assert.rejects(repository.host(controller.signal));assert.equal(wire.calls.length,1);assert.equal(wire.calls[0]!.signal?.aborted,true);
});

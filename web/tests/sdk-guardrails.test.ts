import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createSdkGuardrailsRepository,retireSdkGuardrailsSession} from '../src/lib/sdk-guardrails-repository.ts';
import {GuardrailWriteError} from '../src/lib/guardrail-tenant-mutations.ts';
import {guardrailScopeOverlay} from '../src/lib/guardrail-scope.ts';
import {guardrailsDeferred} from './fixtures/guardrails-api.ts';
import {sdkGuardrailsWire} from './fixtures/sdk-guardrails-api.ts';
const signal=()=>new AbortController().signal;
const payload={policy:'SDK saved policy',model:'openai/mini',replacement_message:'Blocked',config:{},cadence:'every_turn' as const,enabled:true};
async function setup(scoped=false){const wire=sdkGuardrailsWire(),context=wire.context(scoped),repository=createSdkGuardrailsRepository({client:wire.client,context,fetch:wire.fetcher});await repository.host(context,signal());return {wire,context,repository};}
const mutations=(wire:ReturnType<typeof sdkGuardrailsWire>)=>wire.calls.filter(call=>['PUT','PATCH','DELETE'].includes(call.method));
const unknown=(error:unknown)=>error instanceof GuardrailWriteError&&error.kind==='uncertain';
const rejected=(error:unknown)=>error instanceof GuardrailWriteError&&error.kind==='rejected';

test('Guardrails SDK tenant updates use real resources, independent reads and no inherited scope headers',async()=>{
 const {wire,context,repository}=await setup();const rows=await repository.list(context,signal());rows[0].config.local='not persisted';assert.equal(wire.inspect().records[0].config.local,undefined);
 await repository.update(context,'pii_detection',payload,signal());assert.equal((await repository.list(context,signal()))[0].policy,payload.policy);assert.equal(wire.inspect().records[0].policy,payload.policy);
 const [write]=mutations(wire);assert.equal(write.path,'/api/v1/guardrails/pii_detection');const {enabled,...fields}=payload;assert.deepEqual(write.body,{...fields,available:enabled});assert(wire.calls.every(call=>![...call.headers.keys()].some(key=>key.startsWith('x-agentflow-scope-'))));assert.equal(write.headers.get('authorization'),'Bearer guardrails-owner-a');
});
test('Guardrails SDK selected tenant stays bound and a mismatched returned tenant cannot dispatch',async()=>{
 const wire=sdkGuardrailsWire(),client=fixtureSession({endpoint:wire.client.endpoint,strategy:wire.client.auth,extra_headers:{'x-agentflow-tenant':'guardrails-b','X-AgentFlow-Scope-Id':'obsolete'} }),context=wire.context(),repository=createSdkGuardrailsRepository({client,session:wire.client,context,fetch:wire.fetcher});
 await repository.host(context,signal());await repository.update(context,'pii_detection',payload,signal());assert.equal(wire.inspect('guardrails-a').records[0].policy,'Do not disclose personal data.');assert.equal(wire.inspect('guardrails-b').records[0].policy,payload.policy);assert(wire.calls.every(call=>call.headers.get('x-agentflow-tenant')==='guardrails-b'));
 wire.setTransform((call,value)=>call.path==='/api/v1/settings'?{...(value as object),tenant_name:'other-tenant'}:value);await assert.rejects(repository.update(context,'pii_detection',payload,signal()),rejected);assert.equal(mutations(wire).length,1);
});
test('Guardrails SDK scoped availability writes the canonical binding and Reset deletes only that override',async()=>{
 const {wire,context,repository}=await setup(true);await repository.binding(context,'pii_detection',true,signal());
 let result=guardrailScopeOverlay(await repository.list(context,signal()),await repository.effective(context,signal()),context);assert.equal(result.records[0].available,true);assert.equal(result.records[0].enabled,false);assert.equal(result.statuses.pii_detection.local,true);
 await repository.binding(context,'pii_detection',null,signal());result=guardrailScopeOverlay(await repository.list(context,signal()),await repository.effective(context,signal()),context);assert.equal(result.records[0].available,false);assert.equal(wire.inspect().records[0].enabled,true);
 const [put,del]=mutations(wire);assert.deepEqual(put.body,{provider_id:'standalone',scope_type:'product',scope_id:context.path!.scope.scope_id,resource_type:'guardrail',resource_id:'pii_detection',binding_action:'add',binding_document:{enabled:true},path:context.path!.path});assert.equal(del.method,'DELETE');assert.equal(del.url.searchParams.get('resource_id'),'pii_detection');assert.ok(del.url.searchParams.get('path'));assert.equal(wire.inspect().bindings.length,0);
 await assert.rejects(repository.update(context,'pii_detection',payload,signal()),rejected);assert.equal(mutations(wire).length,2);
});
test('Guardrails SDK rejects absent booleans, malformed schema/envelopes and wrong acknowledgements before permissive defaults can hide them',async()=>{
 const {wire,context,repository}=await setup();wire.setTransform((call,value)=>{if(call.path==='/api/v1/guardrails'){const changed=structuredClone(value) as any;delete changed[0].available;return changed;}return value;});await assert.rejects(repository.list(context,signal()));
 wire.setTransform((call,value)=>call.path==='/api/v1/guardrails'?{}:value);await assert.rejects(repository.list(context,signal()));wire.setTransform((_call,value)=>value);
 wire.outcomes.set('PATCH /api/v1/guardrails/pii_detection','malformed-ack');await assert.rejects(repository.update(context,'pii_detection',payload,signal()),unknown);assert.equal(mutations(wire).length,1);assert.equal(wire.inspect().records[0].policy,payload.policy);
});
test('Guardrails SDK rejects retired field aliases while preserving unsupported configuration',async()=>{
 const {wire,context,repository}=await setup();wire.state().records[0].config={flag:true};wire.state().records[0].config_schema={type:'object',properties:{flag:{type:'boolean'}},required:['flag']};
 wire.setTransform((call,value)=>{if(call.path==='/api/v1/guardrails'){const data=structuredClone(value) as any;for(const row of data){row.availableInCatalog=row.available;delete row.available;}return data;}return value;});await assert.rejects(repository.list(context,signal()));wire.setTransform((_call,value)=>value);assert.equal((await repository.list(context,signal()))[0].config.flag,true);
 const model=await repository.models(context,signal());assert.equal(model.find(value=>value.id==='anthropic/sonnet')?.disabled,true);assert.equal(model.find(value=>value.id==='openai/mini')?.label,'Mini');
});
test('Guardrails SDK rechecks revoked management and publishes read-only authority before any PUT',async()=>{
 const {wire,context,repository}=await setup(),events:any[]=[];repository.subscribeHost!(host=>events.push(host));wire.identities.get('guardrails-owner-a')!.manage=false;
 await assert.rejects(repository.update(context,'pii_detection',payload,signal()),rejected);assert.equal(mutations(wire).length,0);assert.equal(events.at(-1).canManageTenant,false);assert.equal((await repository.list(context,signal())).length,3);
});
test('Guardrails SDK principal replacement cannot write using a former same-ID draft',async()=>{
 const {wire,context,repository}=await setup();wire.control.token='guardrails-owner-b';await assert.rejects(repository.update(context,'pii_detection',payload,signal()),rejected);assert.equal(mutations(wire).length,0);await repository.host(context,signal());assert.equal((await repository.list(context,signal()))[0].policy,'Independently saved tenant B policy');
});
test('Guardrails SDK late A identity cannot replace newer B or regain authority after an A/B/A epoch',async()=>{
 const {wire,context,repository}=await setup(),held=guardrailsDeferred(),entered=guardrailsDeferred();let hold=true;
 wire.setBefore(async call=>{if(call.path==='/api/v1/settings'&&hold){hold=false;entered.resolve();await held.promise;}});
 const pending=repository.update(context,'pii_detection',payload,signal());await entered.promise;wire.control.token='guardrails-owner-b';await repository.host(context,signal());wire.control.token='guardrails-owner-a';await repository.host(context,signal());held.resolve();await assert.rejects(pending,rejected);assert.equal(mutations(wire).length,0);assert.equal((await repository.list(context,signal()))[0].policy,'Do not disclose personal data.');
});
test('Guardrails SDK applied and unapplied loss are unknown and never automatically replayed',async()=>{
 for(const outcome of ['lost-before','lost-after'] as const){const {wire,context,repository}=await setup();wire.outcomes.set('PATCH /api/v1/guardrails/pii_detection',outcome);await assert.rejects(repository.update(context,'pii_detection',payload,signal()),unknown);wire.outcomes.clear();const read=await repository.list(context,signal());assert.equal(read[0].policy,outcome==='lost-after'?payload.policy:'Do not disclose personal data.');assert.equal(mutations(wire).length,1);}
});
test('Guardrails SDK rejects known 4xx and prevents401 refresh from replaying the write',async()=>{
 for(const status of [422,403,401]){const {wire,context,repository}=await setup();wire.failures.set('PATCH /api/v1/guardrails/pii_detection',status);await assert.rejects(repository.update(context,'pii_detection',payload,signal()),rejected);assert.equal(mutations(wire).length,1);assert.equal(wire.inspect().records[0].policy,'Do not disclose personal data.');}
});
test('Guardrails SDK detects changed ancestry and wrong context before a scoped mutation',async()=>{
 const {wire,context,repository}=await setup(true);wire.setTransform((call,value)=>call.path==='/api/v1/admin/scopes/path'?{...(value as object),path:[{...context.path!.scope,scope_id:'different'}]}:value);await assert.rejects(repository.binding(context,'pii_detection',true,signal()),rejected);assert.equal(mutations(wire).length,0);
 await assert.rejects(repository.list(wire.context(),signal()));
});
test('Guardrails SDK cancellation and retired original sessions/targets prevent future dispatch',async()=>{
 const {wire,context,repository}=await setup(),aborted=new AbortController();aborted.abort();const count=wire.calls.length;await assert.rejects(repository.list(context,aborted.signal));assert.equal(wire.calls.length,count);
 repository.retire!();await assert.rejects(repository.update(context,'pii_detection',payload,signal()),rejected);assert.equal(wire.calls.length,count);
 const next=createSdkGuardrailsRepository({client:wire.client,context,fetch:wire.fetcher});await next.host(context,signal());retireSdkGuardrailsSession(wire.client);const before=wire.calls.length;await assert.rejects(next.list(context,signal()));assert.equal(wire.calls.length,before);
});

test('Guardrails SDK freezes the original bearer through dispatch and requires a fresh actor read before confirmation',async()=>{
 const {wire,context,repository}=await setup();wire.setBefore(async call=>{if(call.method==='PATCH')wire.control.token='guardrails-owner-b';});await repository.update(context,'pii_detection',payload,signal());assert.equal(mutations(wire)[0].headers.get('authorization'),'Bearer guardrails-owner-a');assert.equal(wire.inspect('guardrails-a').records[0].policy,payload.policy);assert.equal(wire.inspect('guardrails-b').records[0].policy,'Independently saved tenant B policy');await assert.rejects(repository.list(context,signal()));assert.equal((await repository.list(context,signal()))[0].policy,'Independently saved tenant B policy');
});

test('Guardrails SDK an obsolete failed host probe cannot revoke a newer verified actor',async()=>{
 const {wire,context,repository}=await setup(),held=guardrailsDeferred(),entered=guardrailsDeferred(),events:any[]=[];repository.subscribeHost!(host=>events.push(host));let hold=true;
 wire.setBefore(async call=>{if(call.path==='/api/v1/settings'&&hold){hold=false;entered.resolve();await held.promise;}});const older=repository.host(context,signal());await entered.promise;wire.control.token='guardrails-owner-b';const newer=await repository.host(context,signal());wire.failures.set('GET /api/v1/settings',503);held.resolve();await assert.rejects(older);assert.equal(events.at(-1).identity,newer.identity);assert.equal(events.at(-1).canManageTenant,true);wire.failures.clear();assert.equal((await repository.list(context,signal()))[0].policy,'Independently saved tenant B policy');
});

test('Guardrails SDK encodes custom IDs once and rejects unrelated tenant availability fields',async()=>{
 const {wire,context,repository}=await setup(),id='custom /?#検査';wire.state().records[0].id=id;await repository.update(context,id,payload,signal());assert.equal(mutations(wire)[0].path,'/api/v1/guardrails/'+encodeURIComponent(id));assert.equal(wire.inspect().records[0].policy,payload.policy);await assert.rejects(repository.update(context,id,{...payload,available:true} as any,signal()),rejected);assert.equal(mutations(wire).length,1);
});

import {resourceAuthor} from './fixtures/resource-author.ts';
import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createSdkArtifactsRepository,retireSdkArtifactsSession} from '../src/lib/sdk-artifacts-repository.ts';
import {artifactsContextKey,ArtifactWriteError} from '../src/lib/artifacts.ts';
import type {ArtifactAvailabilityCommand} from '../src/lib/artifacts.ts';
import {sdkArtifactsApi} from './fixtures/sdk-artifacts-api.ts';
import {authorizedPath} from './fixtures/sdk-agents-api.ts';
import { parseArtifact } from "../src/lib/responses/artifacts.ts";
import {artifactDraftMatches,artifactRevision,readArtifactDraft} from '../src/lib/artifact-drafts.ts';
import type {ArtifactAuthoringIntent,ArtifactDraftOccurrence,ArtifactAuthoringUpdate} from '../src/lib/artifact-authoring.ts';
import {createArtifactAuthoringHost} from '../src/lib/artifact-authoring-host.ts';
const signal=()=>new AbortController().signal;
async function setup(scoped=false){
 const wire=sdkArtifactsApi(),context={provider:wire.base.core.scopeProviders[0]!,path:scoped?structuredClone(authorizedPath):null};
 const client=fixtureSession({endpoint:'https://sdk.example.invalid',strategy:{headers:async()=>({Authorization:'Bearer fixture-artifacts'}),refresh:async()=>{}},extra_headers:{'X-AgentFlow-Scope-Id':'stale'} });
 const repository=createSdkArtifactsRepository({client,context,fetch:wire.fetcher}),key=artifactsContextKey(context);await repository.host(key,signal());
 const scope=context.path?.scope,command:ArtifactAvailabilityCommand={context:key,id:'type-user',available:false,mode:scoped?'scope':'tenant',binding:{provider_id:context.provider.provider_id,scope_type:scope?.scope_type??'tenant',scope_id:scope?.scope_id??null,path:context.path?.path??[],resource_type:'artifact_type',resource_id:'type-user',binding_action:'remove',binding_document:{enabled:false}}};
 return{wire,context,client,repository,key,command};
}
const writes=(wire:ReturnType<typeof sdkArtifactsApi>)=>wire.calls.filter(call=>['PATCH','PUT','DELETE'].includes(call.method));
test('Artifacts SDK uses real parser and independent tenant readback without ambient scope headers',async()=>{
 const {wire,repository,key,command}=await setup();assert.equal((await repository.listTypes(key,signal())).length,4);
 assert.equal((await repository.setAvailability(command,signal())).available,false);assert.equal((await repository.retrieveType(key,'type-user',signal())).available,false);
 assert.deepEqual(writes(wire).map(call=>call.body),[{available:false}]);assert(wire.calls.every(call=>call.scope===null));
});
test('Artifacts SDK revokes stale permission or principal before a write and retires with its session',async()=>{
 const {wire,repository,key,command,client}=await setup();wire.base.identity.admin=false;
 await assert.rejects(repository.setAvailability(command,signal()),error=>error instanceof ArtifactWriteError&&error.definite);assert.equal(writes(wire).length,0);
 wire.base.identity.admin=true;wire.base.identity.user='other-principal';await assert.rejects(repository.setAvailability(command,signal()),ArtifactWriteError);assert.equal(writes(wire).length,0);
 await repository.host(key,signal());retireSdkArtifactsSession(client);await assert.rejects(repository.listTypes(key,signal()));
});
test('Artifacts SDK distinguishes applied lost response and definite rejection without replay',async()=>{
 const {wire,repository,key,command}=await setup();wire.failures.set('PATCH /api/v1/artifact-types/type-user',422);
 await assert.rejects(repository.setAvailability(command,signal()),error=>error instanceof ArtifactWriteError&&error.definite);assert.equal(wire.types[1]!.available,true);
 wire.failures.clear();wire.lostAfter.add('PATCH /api/v1/artifact-types/type-user');await assert.rejects(repository.setAvailability(command,signal()),error=>error instanceof ArtifactWriteError&&!error.definite);
 assert.equal((await repository.retrieveType(key,'type-user',signal())).available,false);assert.equal(writes(wire).length,2);
});
test('Artifacts SDK uses scoped binding and effective readback while preserving the tenant flag',async()=>{
 const {wire,repository,key,command}=await setup(true);const saved=await repository.setAvailability(command,signal());assert.equal(saved.available,false);assert.equal(wire.types[1]!.available,true);
 assert.equal((await repository.retrieveType(key,'type-user',signal())).available,false);assert.deepEqual(writes(wire).map(call=>[call.path,call.body]),[['/api/v1/admin/scopes/resource-bindings',command.binding]]);
 wire.base.core.scopePaths.set(authorizedPath.scope.scope_id,{...authorizedPath,path:[]});await assert.rejects(repository.setAvailability({...command,available:true},signal()),ArtifactWriteError);assert.equal(writes(wire).length,1);
});
test('Artifacts SDK rejects mismatched context and cancels reads before dispatch',async()=>{
 const {wire,repository,key}=await setup();const before=wire.calls.length;await assert.rejects(repository.listTypes('wrong-context',signal()));const abort=new AbortController();abort.abort();await assert.rejects(repository.listTypes(key,abort.signal));assert.equal(wire.calls.length,before);
});
test('Artifacts recovery follows its original context across repository replacement and stays private to its principal',async()=>{
 const {wire,repository,key,command,client,context}=await setup();const current=await repository.retrieveType(key,command.id,signal());const change={command,label:'Quarterly brief',targetLabel:'Tenant',current};repository.recovery.current=change;
 wire.lostAfter.add('PATCH /api/v1/artifact-types/type-user');await assert.rejects(repository.setAvailability(command,signal()));
 const nextContext={provider:context.provider,path:structuredClone(authorizedPath)},next=createSdkArtifactsRepository({client,context:nextContext,fetch:wire.fetcher});await next.host(artifactsContextKey(nextContext),signal());
 assert.equal(next.recovery.current?.command.context,key);assert.equal((await next.recovery.verify!(change,signal())).available,false);assert.equal(writes(wire).length,1);
 wire.base.identity.user='other-user';await next.host(artifactsContextKey(nextContext),signal());assert.equal(next.recovery.current,null);await assert.rejects(repository.recovery.verify!(change,signal()));
});
async function authoringSetup(){
 const state=await setup(),{wire,key,context}=state;
 const intent:ArtifactAuthoringIntent={id:'intent-one',contextKey:key,context,tenantId:wire.base.identity.tenant,preferredAgentId:null,origin:'/configuration/artifacts',seed:{label:'Seed title',description:'Seed description'},prompt:'Design Seed title: Seed description'};
 const occurrence=readArtifactDraft(parseArtifact(wire.drafts[0]),{artifactId:'draft-renderer-one',conversationId:'conversation-sdk-tools',attemptId:'attempt-one',occurrenceId:'occurrence-one'},{edit:true,save:true});
 return{...state,intent,occurrence,authoring:state.repository.authoring!,request:{cancelled:false}};
}
test('Artifacts authoring SDK preserves the content envelope and accepts only independently read saved values',async()=>{
 const {wire,authoring,intent,occurrence,request}=await authoringSetup();
 wire.failures.set('PATCH /api/v1/artifacts/draft-renderer-one/content',501);const unavailable=await authoring.save(intent,occurrence,{...occurrence.draft!,example:'{}'},request);assert.equal(unavailable.status,'rejected');assert('message' in unavailable&&unavailable.message.includes('cannot update an artifact draft'));wire.failures.clear();
 const saved=await authoring.save(intent,occurrence,{...occurrence.draft!,definition:'@surface summary catalog=basic\n@root\n<Text id="title">Changed</Text>'},request);
 assert.equal(saved.status,'saved');if(saved.status!=='saved')return;
 assert.deepEqual(saved.occurrence.content.retained,{nested:['keep']});assert.equal((saved.occurrence.content.mdx as Record<string,unknown>).retained,'catalog metadata');
 assert.equal((await authoring.read(intent,saved.occurrence,request)).draft!.definition,saved.occurrence.draft!.definition);
 assert.equal(wire.calls.filter(call=>call.method==='PATCH'&&call.path.endsWith('/content')).length,2);
});
test('Artifacts authoring SDK blocks a changed draft and reconciles a lost save without another PATCH',async()=>{
 const {wire,authoring,intent,occurrence,request}=await authoringSetup();
 (wire.drafts[0]!.content as Record<string,unknown>).changedExternally=true;
 assert.equal((await authoring.save(intent,occurrence,{...occurrence.draft!,example:'{}'},request)).status,'conflict');
 const current=await authoring.read(intent,occurrence,request);wire.lostAfter.add('PATCH /api/v1/artifacts/draft-renderer-one/content');
 wire.failures.set('PATCH /api/v1/artifacts/draft-renderer-one/content',409);assert.equal((await authoring.save(intent,current,{...current.draft!,example:'{}'},request)).status,'conflict');wire.failures.clear();
 const changed={...current.draft!,example:'{"/title":"Recovered"}'};
 assert.equal((await authoring.save(intent,current,changed,request)).status,'unknown');assert.equal((await authoring.save(intent,current,changed,request)).status,'unknown');
 const confirmed=await authoring.read(intent,current,request);assert.deepEqual(JSON.parse(confirmed.draft!.example),{'/title':'Recovered'});assert.equal(wire.calls.filter(call=>call.method==='PATCH').length,2);
});
test('Artifacts authoring SDK finalization loss discovers the durable type and resumes assignment without duplicate creation',async()=>{
 const {wire,authoring,intent,occurrence,request}=await authoringSetup();wire.lostAfter.add('POST /api/v1/artifact-types/from-draft');
 assert.equal((await authoring.finalize(intent,occurrence,request)).status,'unknown');assert.equal((await authoring.finalize(intent,occurrence,request)).status,'unknown');
 const confirmed=await authoring.read(intent,occurrence,request);assert.equal(confirmed.savedType?.id,'created-type-one');assert.equal(confirmed.finalized,true);
 const finalized=await authoring.finalize(intent,confirmed,request);assert.equal(finalized.status,'saved');if(finalized.status!=='saved')return;
 wire.lostAfter.add('PUT /api/v1/agents/90000000-0000-4000-8000-000000000001/artifact-types/created-type-one');assert.equal((await authoring.assign(intent,finalized.type,request)).status,'unknown');assert.equal((await authoring.assign(intent,finalized.type,request)).status,'assigned');
 assert.equal(wire.calls.filter(call=>call.path.endsWith('/from-draft')).length,1);assert.equal(wire.calls.filter(call=>call.method==='PUT'&&call.path.endsWith('/artifact-types/created-type-one')).length,1);
});
test('Artifacts uncertain reads preserve recovery when a draft or finalized type is not yet reflected by the service',async()=>{
 const {wire,authoring,intent,occurrence,request}=await authoringSetup(),draft={...occurrence.draft!,example:'{"/title":"Delayed value"}'};
 wire.failures.set('PATCH /api/v1/artifacts/draft-renderer-one/content',500);assert.equal((await authoring.save(intent,occurrence,draft,request)).status,'unknown');await assert.rejects(authoring.read(intent,occurrence,request),/does not match/);assert.equal((await authoring.save(intent,occurrence,draft,request)).status,'unknown');assert.equal(wire.calls.filter(call=>call.method==='PATCH').length,1);
 const other=await authoringSetup();other.wire.failures.set('POST /api/v1/artifact-types/from-draft',500);assert.equal((await other.authoring.finalize(other.intent,other.occurrence,other.request)).status,'unknown');await assert.rejects(other.authoring.read(other.intent,other.occurrence,other.request),/still unconfirmed/);assert.equal((await other.authoring.finalize(other.intent,other.occurrence,other.request)).status,'unknown');assert.equal(other.wire.calls.filter(call=>call.path.endsWith('/from-draft')).length,1);
});
test('Artifacts authoring SDK sends the seed once and publishes only normalized authoritative occurrences',async()=>{
 const {wire,authoring,intent,request}=await authoringSetup(),updates:ArtifactAuthoringUpdate[]=[];wire.control.childEvents=true;
 const message={id:'seed-message',text:intent.prompt};await authoring.send(intent,null,message,update=>updates.push(update),request);await authoring.send(intent,null,message,update=>updates.push(update),request);
 const accepted=updates.find((update):update is {kind:'occurrence';occurrence:ArtifactDraftOccurrence}=>update.kind==='occurrence');assert.equal(accepted?.occurrence.artifactId,'draft-renderer-one');assert.equal(accepted?.occurrence.attemptId,'call-renderer');
 assert.equal(wire.calls.filter(call=>call.method==='POST'&&call.path.endsWith('/chat')).length,1);assert.equal(wire.calls.find(call=>call.path.endsWith('/chat'))?.body.message,intent.prompt);
 assert(updates.some(update=>update.kind==='text'&&update.complete));
 assert(updates.some(update=>update.kind==='text'&&!update.complete&&update.text==='Designing…'));
 assert(!updates.some(update=>update.kind==='text'&&update.text.includes('Child text')));
 const metadata=wire.calls.find(call=>call.method==='POST'&&call.path==='/api/v1/conversations')!.body.origin_metadata as Record<string,unknown>;
 assert.equal(metadata.surface,'artifacts_settings');assert.deepEqual(metadata.custom_artifact_authoring,{available:true,label:'Seed title',description:'Seed description'});
 const run=wire.calls.find(call=>call.method==='POST'&&call.path.endsWith('/chat'))!.body;
 assert.deepEqual(run.origin_metadata,metadata,'Each generation request must retain the original Settings authoring context.');
 assert.equal(wire.calls.find(call=>call.method==='POST'&&call.path==='/api/v1/conversations')!.body.agent_id,resourceAuthor.id);
 assert.equal(wire.calls.find(call=>call.method==='POST'&&call.path.endsWith('/chat'))!.path,`/api/v1/agents/${resourceAuthor.id}/chat`);
});
test('Artifacts attachment preserves prior and concurrent memberships and refuses a cancelled late draft write',async()=>{
 const {wire,authoring,intent,occurrence,request}=await authoringSetup();const finalized=await authoring.finalize(intent,occurrence,request);assert.equal(finalized.status,'saved');if(finalized.status!=='saved')return;
 const main='90000000-0000-4000-8000-000000000001';(wire.base.core.configs[main].artifact_type_ids as string[]).push('prior-type');
 wire.types.push({...structuredClone(wire.types[1]),id:'prior-type',name:'prior_type'},{...structuredClone(wire.types[1]),id:'concurrent-type',name:'concurrent_type'});
 wire.setBefore(async(path,method)=>{if(method==='PUT'&&path.endsWith('/artifact-types/created-type-one'))(wire.base.core.configs[main].artifact_type_ids as string[]).push('concurrent-type');});
 assert.equal((await authoring.assign(intent,finalized.type,request)).status,'assigned');assert.deepEqual(new Set(wire.base.core.configs[main].artifact_type_ids),new Set(['prior-type','concurrent-type','created-type-one']));
 const fresh=await authoringSetup(),cancel={cancelled:false};fresh.wire.setBefore(async(path,method)=>{if(method==='GET'&&path.endsWith('/draft-renderer-one'))cancel.cancelled=true;});
 const result=await fresh.authoring.save(fresh.intent,fresh.occurrence,{...fresh.occurrence.draft!,example:'{}'},cancel);assert.equal(result.status,'rejected');assert.equal(fresh.wire.calls.filter(call=>call.method==='PATCH').length,0);
});
test('Artifacts assignment reads public membership despite unrelated newer agent configuration fields',async()=>{
 const {wire,authoring,intent,occurrence,request}=await authoringSetup(),main='90000000-0000-4000-8000-000000000001';
 (wire.base.core.configs[main] as Record<string,unknown>).retrieval_mode='automatic';
 const saved=await authoring.finalize(intent,occurrence,request);assert.equal(saved.status,'saved');if(saved.status!=='saved')return;
 assert.equal((await authoring.assign(intent,saved.type,request)).status,'assigned');
 assert(wire.calls.some(call=>call.path===`/api/v1/agents/${main}/artifact-types`&&call.method==='GET'));
 assert(!wire.calls.some(call=>call.path===`/api/v1/agents/${main}`));
});
test('Artifacts authoring only continues a Resource Author conversation opened for the same draft',async()=>{
 const {wire,authoring,intent,request}=await authoringSetup();
 const {conversationId}=await authoring.send(intent,null,{id:'seed',text:intent.prompt},()=>{},request);
 const countStreams=()=>wire.calls.filter(call=>call.method==='POST'&&call.path.endsWith('/chat')).length;
 const otherIntent={...intent,id:'other-intent'};
 await assert.rejects(async()=>authoring.send(otherIntent,conversationId,{id:'follow-up',text:'Continue the other draft'},()=>{},request),/different artifact draft/);
 assert.equal(countStreams(),1);
 await authoring.send(intent,conversationId,{id:'follow-up',text:'Continue the same draft'},()=>{},request);
 assert.equal(countStreams(),2);
});
test('Artifacts generation reports a completed response without an editable renderer draft',async()=>{
 const {wire,authoring,intent,request}=await authoringSetup();wire.drafts[0]!.artifact_type='report';
 await assert.rejects(authoring.send(intent,null,{id:'missing-renderer',text:intent.prompt},()=>{},request),/did not produce an editable artifact draft/);
});
test('Artifacts generation preserves clarifying questions and refuses a missing authoring agent',async()=>{
 const first=await authoringSetup();first.wire.drafts.splice(0);const updates:ArtifactAuthoringUpdate[]=[];
 assert.equal((await first.authoring.send(first.intent,null,{id:'clarification',text:first.intent.prompt},update=>updates.push(update),first.request)).conversationId,'conversation-sdk-tools');
 assert(updates.some(update=>update.kind==='text'&&update.complete));
 const second=await authoringSetup();second.wire.base.core.roots.splice(1);
 await assert.rejects(second.authoring.send(second.intent,null,{id:'missing-author',text:second.intent.prompt},()=>{},second.request));
 assert.equal(second.wire.calls.filter(call=>call.method==='POST'&&call.path.endsWith('/chat')).length,0);
});
test('Artifacts authoring never substitutes a specialist when the canonical main agent is missing',async()=>{
 const {wire,repository,key,intent,authoring,request,occurrence}=await authoringSetup();wire.base.core.roots[0]!.name='Specialist';
 assert.equal((await repository.host(key,signal())).mainAgentId,null);
 await assert.rejects(authoring.send(intent,null,{id:'no-main',text:intent.prompt},()=>{},request));assert.equal(wire.calls.filter(call=>call.method==='POST'&&call.path.endsWith('/chat')).length,0);
 const finalized=await authoring.finalize(intent,occurrence,request);assert.equal(finalized.status,'saved');if(finalized.status!=='saved')return;
 assert.equal((await authoring.assign(intent,finalized.type,request)).status,'rejected');assert.equal(wire.calls.filter(call=>call.method==='PUT'&&call.path.endsWith('/artifact-types/created-type-one')).length,0);
});
test('Artifacts return revalidates the recorded original principal without accepting a newly signed-in identity',async()=>{
 const {wire,repository,intent,authoring,occurrence,request}=await authoringSetup();let returned=0;const host=createArtifactAuthoringHost(repository,async()=>{returned++;});
 const finalized=await authoring.finalize(intent,occurrence,request);assert.equal(finalized.status,'saved');if(finalized.status!=='saved')return;
 await host.record(intent,finalized.occurrence,finalized.type,request);wire.base.identity.user='new-principal';await assert.rejects(host.returnToArtifacts(intent,request));assert.equal(returned,0);
 assert.equal(wire.calls.filter(call=>call.path.endsWith('/from-draft')).length,1);
});
test('Artifact readback compares JSON values without key-order drift and retains real revision dates',async()=>{
 const {wire,authoring,intent,occurrence,request}=await authoringSetup(),draft=occurrence.draft!;
 assert(artifactDraftMatches({...draft,example:'{"b":{"second":2,"first":1},"a":0}'},{...draft,example:'{"a":0,"b":{"first":1,"second":2}}'}));
 const original=parseArtifact(wire.drafts[0]),later=parseArtifact({...wire.drafts[0],updated_at:'2026-11-15T05:00:00Z'});assert.notEqual(artifactRevision(original),artifactRevision(later));
 assert.equal((await authoring.save(intent,occurrence,{...draft,example:'{"value":1e999}'},request)).status,'rejected');assert.equal(wire.calls.filter(call=>call.method==='PATCH').length,0);
});
test('An old authoring mutation cannot adopt a new principal while token acquisition is pending',async()=>{
 const {wire,client,repository,key,authoring,intent,occurrence,request}=await authoringSetup();
 let enter!:()=>void,release!:()=>void,first=true;const entered=new Promise<void>(resolve=>{enter=resolve;}),held=new Promise<void>(resolve=>{release=resolve;}),headers=client.auth.headers.bind(client.auth);
 client.auth.headers=async()=>{if(first){first=false;enter();await held;}return headers();};
 const pending=authoring.save(intent,occurrence,{...occurrence.draft!,example:'{}'},request);await entered;wire.base.identity.user='replacement-user';await repository.host(key,signal());release();
 assert.equal((await pending).status,'rejected');assert.equal(wire.calls.filter(call=>call.method==='PATCH').length,0);
});

test('Artifact details writes only changed fields, reads them back, and guards scope, authority and stale values', async () => {
 const { artifactDetailsFields, ArtifactDetailsConflict } = await import('../src/lib/artifact-details.ts');
 const { wire, repository, key } = await setup();
 const initial = await repository.retrieveType(key, 'type-user', signal());
 const command = { context: key, id: initial.id, baseline: artifactDetailsFields(initial), changes: { label: 'Renewal brief' } };
 const updated = await repository.updateDetails!(command, signal());
 assert.equal(updated.label, 'Renewal brief');
 assert.equal(updated.description, initial.description);
 assert.equal(updated.available, initial.available);
 assert.deepEqual(writes(wire).map(call => call.body), [{ label: 'Renewal brief' }]);
 await assert.rejects(repository.updateDetails!(command, signal()),
  error => error instanceof ArtifactWriteError && error.definite && error.cause instanceof ArtifactDetailsConflict);
 await assert.rejects(repository.updateDetails!({ ...command, id: 'type-system' }, signal()), ArtifactWriteError);
 wire.base.identity.admin = false;
 await assert.rejects(repository.updateDetails!({ ...command, baseline: artifactDetailsFields(updated) }, signal()), ArtifactWriteError);
 assert.equal(writes(wire).length, 1);

 const scoped = await setup(true);
 await assert.rejects(scoped.repository.updateDetails!({ ...command, context: scoped.key }, signal()), ArtifactWriteError);
 assert.equal(writes(scoped.wire).length, 0);
});

import {resourceAuthor} from './fixtures/resource-author.ts';
import {skillWire} from './fixtures/sdk3-contract.ts';
import{test}from'node:test';
import assert from'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import{createSdkSkillsRepository,retireSdkSkillsSession}from'../src/lib/sdk-skills-repository.ts';
import{createSdkSkillsAuthoringHost}from'../src/lib/sdk-skills-authoring.ts';
import{SkillsSaveError}from'../src/lib/skills-save.ts';
import{SkillsDeleteError}from'../src/lib/skills-delete.ts';
import{skillsAvailabilityBinding,skillsAvailabilityTarget}from'../src/lib/skills-availability.ts';
import{skillsContextKey}from'../src/lib/skills.ts';
import{SKILLS_AUTHORING_PROMPT,SKILLS_AUTHORING_PREFILL,SkillsArtifactWriteError,type SkillsAuthoringIntent}from'../src/lib/skills-authoring.ts';
import{sdkSkillsApi}from'./fixtures/sdk-skills-api.ts';
import{authorizedPath}from'./fixtures/sdk-agents-api.ts';
const signal=()=>new AbortController().signal;
async function setup(scoped=false){
 const wire=sdkSkillsApi(),context={provider:wire.base.core.scopeProviders[0]!,path:scoped?structuredClone(authorizedPath):null};
 const client=fixtureSession({endpoint:'https://sdk.example.invalid',strategy:{headers:async()=>({Authorization:'Bearer fixture-skills'}),refresh:async()=>{throw Error('No refresh expected');}},extra_headers:{'X-AgentFlow-Scope-Id':'stale-scope'} });
 const repository=createSdkSkillsRepository({client,session:client,context,fetch:wire.fetcher});await repository.readAccess(signal());return{wire,client,context,repository};
}
const changes=(wire:ReturnType<typeof sdkSkillsApi>)=>wire.calls.filter(call=>['PUT','DELETE','PATCH'].includes(call.method)||call.method==='POST'&&['/api/v1/skills','/api/v1/conversations'].includes(call.path));
test('Skills SDK exact CRUD/file/revision contracts persist independently and strip ambient scope',async()=>{
 const{wire,repository}=await setup();assert.equal((await repository.list(signal()))[0]!.name,'sdk-appointments');const original=await repository.retrieve('skill-sdk-a',signal());
 const preview=await repository.importPreview({'SKILL.md':'Exact import'},signal());assert.equal(preview.name,'sdk-imported');assert.equal(preview.files['references/import.md'],'\nExact imported text\n');
 const payload={description:'Raw changed description',body:'\n# Raw body\n',tags:['same','same'],required_tools:['calendar'],files:{'references/guide.md':'\n"raw" \\slashes\n'},delete_files:['scripts/check.py'],expected_revision:original.revision};
 await repository.update(original.id,payload,signal());assert.equal((await repository.retrieve(original.id,signal())).body,payload.body);assert.equal(await repository.content(original.id,'references/guide.md',signal()),payload.files['references/guide.md']);assert.equal((await repository.retrieve(original.id,signal())).files.length,1);
 assert.deepEqual(changes(wire)[0]!.body,payload);const created=await repository.create({...preview,name:'sdk-created'},signal());assert.equal((await repository.findByName('sdk-created',signal())).id,created.id);await repository.delete(created.id,signal());assert.equal(await repository.exists(created.id,signal()),false);
 assert(wire.calls.every(call=>Object.keys(call.scope).length===0));assert(!wire.calls.some(call=>/\/agents\/[^/]+\/skills/.test(call.path)));
});
test('Skills SDK applied lost responses reconcile original create/update/delete without mutation replay',async()=>{
 const{wire,repository}=await setup(),content={name:'lost-created',description:'Lost create',body:'# Lost',tags:[],required_tools:[],files:{'a.md':'Raw'}};
 wire.lostAfter.add('POST /api/v1/skills');await assert.rejects(repository.create(content,signal()),error=>error instanceof SkillsSaveError&&error.outcome==='unknown');const created=await repository.findByName(content.name,signal());
 wire.lostAfter.add('PATCH /api/v1/skills/'+created.id);await assert.rejects(repository.update(created.id,{...content,name:undefined,description:'Lost update',expected_revision:1},signal()),error=>error instanceof SkillsSaveError&&error.outcome==='unknown');assert.equal((await repository.retrieve(created.id,signal())).description,'Lost update');
 wire.lostAfter.add('DELETE /api/v1/skills/'+created.id);await assert.rejects(repository.delete(created.id,signal()),error=>error instanceof SkillsDeleteError&&error.outcome==='unknown');assert.equal(await repository.exists(created.id,signal()),false);assert.equal(changes(wire).length,3);
});
test('Skills SDK rejects stale revision, member access and a replacement principal before write',async()=>{
 const{wire,repository}=await setup(),payload={description:'Cannot redirect',body:'Body',tags:[],files:{},required_tools:[],expected_revision:6};
 await assert.rejects(repository.update('skill-sdk-a',payload,signal()),error=>error instanceof SkillsSaveError&&error.status===409&&error.outcome==='rejected');
 wire.base.identity.admin=false;await assert.rejects(repository.update('skill-sdk-a',{...payload,expected_revision:7},signal()),error=>error instanceof SkillsSaveError&&error.outcome==='rejected');assert.equal((await repository.readAccess(signal())).permissions.create,false);assert.equal((await repository.list(signal())).length,1);
 wire.base.identity.admin=true;wire.base.identity.user='replacement';await assert.rejects(repository.readAccess(signal()),/principal/);await assert.rejects(repository.delete('skill-sdk-a',signal()));assert.equal(changes(wire).length,0);
});
test('Skills SDK rejects missing raw enablement, wrong file identity and late retired reads',async()=>{
 const{wire,repository,client}=await setup();wire.malformed.set('GET /api/v1/skills',[{...skillWire(wire.records[0]!),available:undefined}]);await assert.rejects(repository.list(signal()),/available/);wire.malformed.clear();
 wire.malformed.set('GET /api/v1/skills/skill-sdk-a/files/references/guide.md',{path:'references/other.md',content:'Wrong owner'});await assert.rejects(repository.content('skill-sdk-a','references/guide.md',signal()),/identity/);wire.malformed.clear();
 let release!:()=>void,entered!:()=>void;const started=new Promise<void>(resolve=>{entered=resolve;});wire.setBefore(async(path)=>{if(path==='/api/v1/skills'){entered();await new Promise<void>(resolve=>{release=resolve;});}});
 const pending=repository.list(signal());await started;retireSdkSkillsSession(client);release();await assert.rejects(pending,/session ended/);await assert.rejects(repository.retrieve('skill-sdk-a',signal()),/session ended/);
});
test('Skills SDK scoped availability binds exact leaf and independently reloads policy without changing tenant data',async()=>{
 const{wire,repository,context}=await setup(true),binding=skillsAvailabilityBinding(skillsAvailabilityTarget(context),'skill-sdk-a',false);await repository.upsertBinding(binding,signal());assert.equal(wire.records[0]!.available,true);assert.equal((await repository.list(signal()))[0]!.available,false);assert.equal((await repository.retrieve('skill-sdk-a',signal())).available,false);
 const write=changes(wire).find(call=>call.path.endsWith('/resource-bindings'))!;assert.deepEqual(write.body,{provider_id:binding.provider_id,scope_type:binding.scope_type,scope_id:binding.scope_id,path:binding.path,resource_type:'skill',resource_id:'skill-sdk-a',binding_action:'remove',binding_document:{enabled:false}});
 await assert.rejects(repository.upsertBinding({...binding,scope_id:'other'},signal()));assert.equal(changes(wire).length,1);
});
test('Skills SDK concurrent file preparation accepts reversed same-owner authority checks',async()=>{
 const{wire,repository}=await setup();let release!:()=>void,entered!:()=>void,settings=0;const started=new Promise<void>(resolve=>{entered=resolve;});
 wire.setBefore(async(path)=>{if(path==='/api/v1/settings'&&++settings===1){entered();await new Promise<void>(resolve=>{release=resolve;});}});
 const first=repository.content('skill-sdk-a','references/guide.md',signal());await started;
 const second=await repository.content('skill-sdk-a','scripts/check.py',signal());release();assert.equal(second,'print("ready")\n');assert.equal(await first,'# SDK guide\nExact saved content.');
});
test('Skills SDK rejects an old enablement request after management access is revoked and restored during credential acquisition',async()=>{
 const wire=sdkSkillsApi(),context={provider:wire.base.core.scopeProviders[0]!,path:null};
 let pause=false,release!:()=>void,entered!:()=>void;const started=new Promise<void>(resolve=>{entered=resolve;});
 const client=fixtureSession({endpoint:'https://sdk.example.invalid',strategy:{headers:async()=>{if(pause){pause=false;entered();await new Promise<void>(resolve=>{release=resolve;});}return{Authorization:'Bearer fixture-skills'};},refresh:async()=>{throw Error('No refresh expected');}} });
 const repository=createSdkSkillsRepository({client,session:client,context,fetch:wire.fetcher});await repository.readAccess(signal());
 pause=true;const pending=repository.setEnabled('skill-sdk-a',false,signal());await started;
 wire.base.identity.admin=false;assert.equal((await repository.readAccess(signal())).permissions.availability,false);
 wire.base.identity.admin=true;assert.equal((await repository.readAccess(signal())).permissions.availability,true);
 release();await assert.rejects(pending);assert.equal(changes(wire).length,0);assert.equal(wire.records[0]!.available,true);
});
test('Skills SDK preserves source classification and treats managed records as read-only without inferring grants',async()=>{
 const{wire,repository}=await setup();wire.records[0]!.source='system';wire.records[0]!.editable=false;assert.equal((await repository.list(signal()))[0]!.source,'System');wire.records[0]!.source='custom';wire.records[0]!.editable=true;assert.equal((await repository.list(signal()))[0]!.source,'User');wire.records[0]!.managed=true;assert.equal((await repository.retrieve('skill-sdk-a',signal())).editable,false);assert.equal((await repository.list(signal()))[0]!.source,'User');assert.equal(changes(wire).length,0);
});
async function authoringSetup(){
 const state=await setup(),intent:SkillsAuthoringIntent={id:'intent-skills',contextKey:skillsContextKey(state.context),context:state.context,origin:'/configuration/skills?filter=original#return',prompt:SKILLS_AUTHORING_PROMPT,prefill:SKILLS_AUTHORING_PREFILL,autoSend:true as const};let returned=0;
 const host=createSdkSkillsAuthoringHost({repository:state.repository,intent,onCreated:()=>{returned++;}}),conversation=await host.startNewConversation(signal()),response=await host.send(conversation,SKILLS_AUTHORING_PROMPT,signal()),occurrence=response.occurrences[0]!;
 return{...state,host,conversation,response,occurrence,returned:()=>returned};
}
test('Skills SDK authoring uses fresh native conversation, exact prompt and preserved draft envelope through save/create/marker/return',async()=>{
 const{wire,host,conversation,occurrence,returned}=await authoringSetup();const createConversation=wire.calls.find(call=>call.path==='/api/v1/conversations'&&call.method==='POST')!;assert.equal(createConversation.body.origin_type,'user_chat');assert.equal((wire.calls.find(call=>call.path.endsWith('/chat'))!.body.message as string),SKILLS_AUTHORING_PROMPT);
 (wire.artifacts[0]!.content as Record<string,unknown>).retained={key:'keep'};let artifact=await host.read(occurrence,signal());const content={...artifact.content,description:'Exact local metadata',body:'\n# New body\n',files:{'references/new.md':'\nExact raw\n'}};artifact=await host.actions!.save(artifact,content,signal());assert.deepEqual((wire.artifacts[0]!.content as Record<string,unknown>).retained,{key:'keep'});assert.equal(wire.calls.find(call=>call.path.endsWith('/content')&&call.method==='PATCH')!.body.expectedUpdatedAt,'2026-11-19T05:00:00Z');
 const created=await host.actions!.create!(content,signal());const confirmed=await host.actions!.confirmSkill(created.id,content.name,signal());assert.deepEqual(confirmed.files,content.files);artifact=await host.actions!.record(artifact,created.id,signal());assert.equal(artifact.state.skill_id,created.id);assert.equal(typeof artifact.state.created_at,'string');assert.equal(artifact.editable,false);await host.actions!.returnToSkills({id:created.id,name:created.name},signal());assert.equal(returned(),1);assert.equal(artifact.sdkSource!.conversationId,conversation);assert(!wire.calls.some(call=>/\/agents\/[^/]+\/skills/.test(call.path)));
});
test('Skills SDK authoring lost content/marker readback retains original receipt without repeating writes',async()=>{
 const{wire,host,occurrence}=await authoringSetup();let artifact=await host.read(occurrence,signal());const content={...artifact.content,description:'Lost content write'};wire.lostAfter.add('PATCH /api/v1/artifacts/'+artifact.id+'/content');await assert.rejects(host.actions!.save(artifact,content,signal()),error=>error instanceof SkillsArtifactWriteError&&error.outcome==='unknown');artifact=await host.read(occurrence,signal());assert.equal(artifact.content.description,content.description);
 const created=await host.actions!.create!(artifact.content,signal());wire.lostAfter.add('PATCH /api/v1/artifacts/'+artifact.id+'/state');await assert.rejects(host.actions!.record(artifact,created.id,signal()),error=>error instanceof SkillsArtifactWriteError&&error.outcome==='unknown');const read=await host.read(occurrence,signal());assert.equal(read.state.skill_id,created.id);assert.equal(wire.calls.filter(call=>call.method==='PATCH'&&call.path.includes('/artifacts/')).length,2);
});
test('Skills SDK authoring rejects same-client principal refresh and old-conversation occurrences before later stages',async()=>{
 const{wire,host,occurrence,returned}=await authoringSetup(),artifact=await host.read(occurrence,signal());await host.startNewConversation(signal());await assert.rejects(async()=>host.read(occurrence,signal()),/retired conversation/);
 wire.base.identity.user='replacement';await assert.rejects(host.actions!.save(artifact,{...artifact.content,description:'Wrong actor'},signal()),SkillsArtifactWriteError);await assert.rejects(host.actions!.create!(artifact.content,signal()));await assert.rejects(host.actions!.returnToSkills({id:'skill-sdk-a',name:'sdk-appointments'},signal()));assert.equal(returned(),0);assert.equal(wire.calls.filter(call=>call.path.startsWith('/api/v1/skills')&&call.method==='POST').length,0);
});
test('Skills SDK sends the accepted generic origin on both fresh conversation and actual stream without Artifact-specific grants',async()=>{
 const{wire}=await authoringSetup(),created=wire.calls.find(call=>call.path==='/api/v1/conversations'&&call.method==='POST')!.body,streamed=wire.calls.find(call=>call.path.endsWith('/chat'))!.body;
 assert.equal(streamed.origin_type,'user_chat');assert.deepEqual(streamed.origin_metadata,created.origin_metadata);assert.equal((streamed.origin_metadata as Record<string,unknown>).surface,'skills_settings');assert.equal('custom_artifact_authoring'in(streamed.origin_metadata as object),false);assert.equal('skill_authoring'in(streamed.origin_metadata as object),false);
});
test('Skills SDK preserves a legitimate clarification and rejects a wrong emitted artifact type honestly',async()=>{
 const state=await setup(),intent:SkillsAuthoringIntent={id:'clarification',contextKey:skillsContextKey(state.context),context:state.context,origin:'/configuration/skills',prompt:SKILLS_AUTHORING_PROMPT,prefill:SKILLS_AUTHORING_PREFILL,autoSend:true as const},host=createSdkSkillsAuthoringHost({repository:state.repository,intent,onCreated:()=>{}});
 state.wire.control.draftType=null;const conversation=await host.startNewConversation(signal()),result=await host.send(conversation,'Which requests?',signal());assert.equal(result.occurrences.length,0);assert.equal(result.text,'What representative requests should this skill handle?');
 state.wire.control.draftType='report';const wrong=await host.startNewConversation(signal());await assert.rejects(host.send(wrong,SKILLS_AUTHORING_PROMPT,signal()),/draft_skill/);assert.equal(state.wire.calls.filter(call=>call.path==='/api/v1/skills'&&call.method==='POST').length,0);
});
test('Skills SDK starts and continues with Resource Author by ID and rejects a namesake',async()=>{
 const{wire,host,conversation}=await authoringSetup();
 const author=wire.base.core.roots.find(row=>row.id===resourceAuthor.id)!;
 author.display_name='Workspace Author';
 await host.send(conversation,'Continue the same skill',signal());
 assert.equal(wire.calls.find(call=>call.path==='/api/v1/conversations'&&call.method==='POST')!.body.agent_id,resourceAuthor.id);
 assert.deepEqual(wire.calls.filter(call=>call.path.endsWith('/chat')).map(call=>call.path),['/api/v1/agents/'+resourceAuthor.id+'/chat','/api/v1/agents/'+resourceAuthor.id+'/chat']);
 Object.assign(author,{is_system:false,id:'90000000-0000-4000-8000-000000000099'});
 await assert.rejects(host.startNewConversation(signal()),/author|permission/i);
 assert.equal(wire.calls.filter(call=>call.method==='POST'&&call.path==='/api/v1/conversations').length,1);
});
test('Skills SDK retries an explicitly failed provider turn but never blindly repeats an unconfirmed send',async()=>{
 const state=await setup(),intent:SkillsAuthoringIntent={id:'retry-provider',contextKey:skillsContextKey(state.context),context:state.context,origin:'/configuration/skills',prompt:SKILLS_AUTHORING_PROMPT,prefill:SKILLS_AUTHORING_PREFILL,autoSend:true as const},host=createSdkSkillsAuthoringHost({repository:state.repository,intent,onCreated:()=>{}});
 const conversation=await host.startNewConversation(signal());state.wire.control.streamFailure=true;await assert.rejects(host.send(conversation,SKILLS_AUTHORING_PROMPT,signal()),/did not complete/);state.wire.control.streamFailure=false;assert.equal((await host.send(conversation,SKILLS_AUTHORING_PROMPT,signal())).occurrences.length,1);
 const unknown=await host.startNewConversation(signal()),path='/api/v1/agents/'+resourceAuthor.id+'/chat',before=state.wire.calls.filter(call=>call.path===path).length;state.wire.failures.set('POST '+path,503);await assert.rejects(host.send(unknown,SKILLS_AUTHORING_PROMPT,signal()));state.wire.failures.clear();await assert.rejects(host.send(unknown,SKILLS_AUTHORING_PROMPT,signal()));assert.equal(state.wire.calls.filter(call=>call.path===path).length,before+1);
});

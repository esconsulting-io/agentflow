import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {reactive} from 'vue';
import {createSdkMentionsRepository,retireSdkMentionsSession} from '../src/lib/sdk-mentions-repository.ts';
import {MentionSaveRejected,MentionDeleteRejected,MentionCreateRejected,parseMentionDetail} from '../src/lib/mentions-repository.ts';
import {buildMentionDraft,buildMentionSaveInput} from '../src/lib/mentions-draft.ts';
import {sdkMentionsApi} from './fixtures/sdk-mentions-api.ts';
import {authorizedPath} from './fixtures/sdk-agents-api.ts';
const signal=()=>new AbortController().signal;
const identity={id:'mention-sdk-a',key:'sdk_priority',operationId:'save-a'};
const writes=(wire:ReturnType<typeof sdkMentionsApi>)=>wire.calls.filter(call=>call.path.startsWith('/api/v1/mention-types')&&call.method!=='GET');
async function setup(scoped=false){const wire=sdkMentionsApi(),control={token:'owner-a'},client=fixtureSession({endpoint:'https://mentions-sdk.invalid',strategy:{headers:async()=>({Authorization:'Bearer '+control.token}),refresh:async()=>{throw Error('Refresh forbidden');}},extra_headers:{'X-AgentFlow-Scope-Id':'obsolete'} });const context={provider:wire.base.core.scopeProviders[0]!,path:scoped?authorizedPath:null},repository=createSdkMentionsRepository({client,context:reactive(context),fetch:wire.fetcher});await repository.host(signal());return{wire,control,client,context,repository};}
const input=(wire:ReturnType<typeof sdkMentionsApi>)=>({...buildMentionSaveInput(buildMentionDraft(parseMentionDetail(wire.records[0],'mention-sdk-a'))),description:'Updated SDK description'});
test('Mentions SDK maps complete inventory, independent source detail, providers and capped search through real parsers',async()=>{
 const {wire,repository}=await setup();assert.equal((await repository.list({enabledOnly:false},signal()))[0].label,'SDK Priority');const detail=await repository.retrieve(identity.id,{includeSourceConfig:true},signal());detail.sourceConfig.opaque='local';assert.equal((wire.records[0].source_config as any).opaque,'retained');assert.equal((await repository.providers(signal()))[0].genericSearchAvailable,true);assert.deepEqual(await repository.search!(identity.id,' High ',{limit:5},signal()),[{id:'high',name:'High',subtitle:'Urgent'}]);assert(wire.calls.some(call=>call.search==='?include_unavailable=true'));assert(wire.calls.some(call=>new URLSearchParams(call.search).toString()==='q=+High+&limit=5'));
});
test('Mentions SDK strips inherited scope headers and never treats selected child context as tenant definition authority',async()=>{
 const {wire,repository}=await setup(true);await repository.update!(identity,input(wire),signal());assert.equal(wire.records[0].description,'Updated SDK description');assert(wire.calls.every(call=>![...call.headers.keys()].some(key=>key.startsWith('x-agentflow-scope-'))));assert.equal(writes(wire)[0].method,'PATCH');assert.equal(writes(wire)[0].headers.get('authorization'),'Bearer owner-a');assert(!('is_enabled' in writes(wire)[0].body));assert(!('key' in writes(wire)[0].body));
});
test('Mentions SDK saves preserve opaque metadata and availability and require exact saved ID/key before dispatch',async()=>{
 const {wire,repository}=await setup();await repository.update!(identity,input(wire),signal());assert.equal((await repository.retrieve(identity.id,{includeSourceConfig:true},signal())).sourceConfig.opaque,'retained');assert.equal(wire.records[0].is_enabled,true);await assert.rejects(repository.update!({...identity,key:'replacement'},input(wire),signal()),MentionSaveRejected);assert.equal(writes(wire).length,1);
});
test('Mentions SDK explicit conflict is rejected, lost applied save stays uncertain and reads never replay mutation',async()=>{
 const {wire,repository}=await setup();wire.failures.set('PATCH /api/v1/mention-types/mention-sdk-a',409);await assert.rejects(repository.update!(identity,input(wire),signal()),MentionSaveRejected);wire.failures.clear();wire.lostAfter.add('PATCH /api/v1/mention-types/mention-sdk-a');await assert.rejects(repository.update!(identity,input(wire),signal()),error=>!(error instanceof MentionSaveRejected));assert.equal((await repository.retrieve(identity.id,{includeSourceConfig:true},signal())).description,'Updated SDK description');assert.equal(writes(wire).length,2);
});
test('Mentions SDK a member may read/search without requesting protected source and cannot mutate',async()=>{
 const {wire,repository}=await setup();wire.base.identity.admin=false;const host=await repository.host(signal());assert.equal(host.canManageTenant,false);assert.equal(host.canSearch,true);const detail=await repository.retrieve(identity.id,{includeSourceConfig:true},signal());assert.equal(detail.sourceConfigAvailable,false);assert.equal(wire.calls.at(-1)!.search,'');await assert.rejects(repository.update!(identity,input(wire),signal()),MentionSaveRejected);assert.equal(writes(wire).length,0);
});
test('Mentions SDK actor replacement revokes access and cannot resume an original owner operation',async()=>{
 const {wire,repository}=await setup();const access:any[]=[];repository.subscribeHost!(host=>access.push(host));wire.base.identity.user='replacement';await assert.rejects(repository.update!(identity,input(wire),signal()),MentionSaveRejected);assert.equal(access.at(-1).canManageTenant,null);await assert.rejects(repository.retrieve(identity.id,{includeSourceConfig:true},signal()));assert.equal(writes(wire).length,0);
});
test('Mentions SDK server tenant mismatch and mutated selected tenant header reject before writes',async()=>{
 const {wire,client,context}=await setup();client.transport.extra_headers['x-agentflow-tenant']='sdk-tools-a';const repository=createSdkMentionsRepository({client,context,fetch:wire.fetcher});await repository.host(signal());wire.base.identity.tenant='other';await assert.rejects(repository.update!(identity,input(wire),signal()),MentionSaveRejected);wire.base.identity.tenant='sdk-tools-a';client.transport.extra_headers['x-agentflow-tenant']='changed';await assert.rejects(repository.host(signal()));assert.equal(writes(wire).length,0);
});
test('Mentions SDK malformed inventory/provider/omitted state cannot turn into plausible defaults or absence',async()=>{
 const {wire,repository}=await setup();wire.malformed.set('GET /api/v1/mention-types',{});await assert.rejects(repository.list({enabledOnly:false},signal()));wire.malformed.set('GET /api/v1/mention-types',[{...wire.records[0],is_enabled:undefined}]);await assert.rejects(repository.list({enabledOnly:false},signal()));wire.malformed.set('GET /api/v1/mention-types/providers',[]);assert.deepEqual(await repository.providers(signal()),[]);wire.malformed.set('GET /api/v1/mention-types/providers',[{key:'static',label:'Manual'}]);await assert.rejects(repository.providers(signal()));
});
test('Mentions SDK availability and deletion target captured ID and independently verify saved state/absence',async()=>{
 const {wire,repository}=await setup();await repository.setEnabled!(identity,false,signal());assert.equal((await repository.retrieve(identity.id,{includeSourceConfig:true},signal())).enabled,false);await repository.delete!({...identity,operationId:'delete-a'},signal());assert.deepEqual(await repository.list({enabledOnly:false},signal()),[]);assert.deepEqual(writes(wire).map(call=>[call.method,call.path,call.body]),[['PATCH','/api/v1/mention-types/mention-sdk-a',{available:false}],['DELETE','/api/v1/mention-types/mention-sdk-a',{}]]);
});
test('Mentions SDK locked metadata/system deletion fail before dispatch while locked availability remains supported',async()=>{
 const {wire,repository}=await setup();wire.records[0].locked=true;await assert.rejects(repository.update!(identity,input(wire),signal()),MentionSaveRejected);await assert.rejects(repository.delete!(identity,signal()),MentionDeleteRejected);await repository.setEnabled!(identity,false,signal());assert.equal(writes(wire).length,1);wire.records[0].locked=false;wire.records[0].is_system=true;await assert.rejects(repository.delete!(identity,signal()),MentionDeleteRejected);assert.equal(writes(wire).length,1);
});
test('Mentions SDK system availability uses public identity preflight without forbidden editable source',async()=>{
 const {wire,repository}=await setup();wire.records[0].is_system=true;wire.records[0].locked=true;wire.records[0].created_by_user_id=null;await repository.setEnabled!(identity,false,signal());assert.equal(wire.records[0].is_enabled,false);assert(wire.calls.filter(call=>call.path==='/api/v1/mention-types/mention-sdk-a').every(call=>call.search===''));assert.equal(writes(wire).length,1);
});
test('Mentions SDK manual create omits unsupported fields and uses only an original operation response receipt',async()=>{
 const {wire,repository}=await setup();const value={...input(wire),key:'manual_sdk',is_enabled:true};const result=await repository.create!({operationId:'create-a'},value,signal());assert.equal((await repository.retrieve(result.id,{includeSourceConfig:true},signal())).key,'manual_sdk');assert(!('is_enabled' in writes(wire)[0].body));assert.deepEqual(await repository.creationOutcome!({operationId:'create-a',key:value.key},signal()),{status:'created',id:result.id});assert.deepEqual(await repository.creationOutcome!({operationId:'different-operation',key:value.key},signal()),{status:'unconfirmed'});await assert.rejects(repository.create!({operationId:'create-b'},{...value,is_enabled:false},signal()),MentionCreateRejected);assert.equal(writes(wire).length,1);
});
test('Mentions SDK lost create acknowledgement never adopts same-key inventory or blindly repeats POST',async()=>{
 const {wire,repository}=await setup();wire.lostAfter.add('POST /api/v1/mention-types');await assert.rejects(repository.create!({operationId:'lost'},{...input(wire),key:'lost_sdk',is_enabled:true},signal()),error=>!(error instanceof MentionCreateRejected));assert.equal(wire.records.length,2);assert.deepEqual(await repository.creationOutcome!({operationId:'lost',key:'lost_sdk'},signal()),{status:'unconfirmed'});assert.equal(writes(wire).length,1);
});
test('Mentions SDK repeating an uncertain original creation operation cannot dispatch a second POST',async()=>{
 const {wire,repository}=await setup(),value={...input(wire),key:'uncertain_sdk',is_enabled:true};wire.failures.set('POST /api/v1/mention-types',503);await assert.rejects(repository.create!({operationId:'same-operation'},value,signal()));wire.failures.clear();await assert.rejects(repository.create!({operationId:'same-operation'},value,signal()),error=>!(error instanceof MentionCreateRejected));assert.equal(writes(wire).length,1);assert.equal(wire.records.length,1);
});
test('Mentions SDK authority revoked while preflight detail is pending prevents the captured write',async()=>{
 const {wire,repository}=await setup();let release!:()=>void,entered!:()=>void;const pending=new Promise<void>(resolve=>entered=resolve),held=new Promise<void>(resolve=>release=resolve);wire.setBefore(async(path,method)=>{if(path==='/api/v1/mention-types/mention-sdk-a'&&method==='GET'){entered();await held;}});const save=repository.update!(identity,input(wire),signal());await pending;wire.base.identity.admin=false;await repository.host(signal());release();await assert.rejects(save,MentionSaveRejected);assert.equal(writes(wire).length,0);
});
test('Mentions SDK a bearer refresh during an operation cannot change that operation original authorization',async()=>{
 const {wire,repository,control}=await setup();wire.setBefore(async(path)=>{if(path==='/api/v1/settings')control.token='replacement-token';});await repository.update!(identity,input(wire),signal());assert.equal(writes(wire)[0].headers.get('authorization'),'Bearer owner-a');assert.equal(control.token,'replacement-token');
});
test('Mentions SDK malformed acknowledgement is uncertain, protected source omission is not editable and abort cannot publish a read',async()=>{
 const {wire,repository}=await setup();wire.malformed.set('PATCH /api/v1/mention-types/mention-sdk-a',{...wire.records[0],id:'wrong-id'});await assert.rejects(repository.update!(identity,input(wire),signal()),error=>!(error instanceof MentionSaveRejected));wire.malformed.set('GET /api/v1/mention-types/mention-sdk-a',{...wire.records[0],source_config:undefined});await assert.rejects(repository.retrieve(identity.id,{includeSourceConfig:true},signal()));const request=new AbortController();wire.setBefore(async(path)=>{if(path==='/api/v1/mention-types')request.abort();});await assert.rejects(repository.list({enabledOnly:false},request.signal));assert.equal(writes(wire).length,1);
});
test('Mentions SDK returned ID survives malformed create facts without inventing a server receipt API',async()=>{
 const {wire,repository}=await setup();wire.malformed.set('POST /api/v1/mention-types',{id:'mention-created-1',name:'receipt_sdk'});await assert.rejects(repository.create!({operationId:'receipt'},{...input(wire),key:'receipt_sdk',is_enabled:true},signal()));assert.deepEqual(await repository.creationOutcome!({operationId:'receipt',key:'receipt_sdk'},signal()),{status:'created',id:'mention-created-1'});assert.equal(wire.calls.filter(call=>call.path.includes('receipt')).length,0);
});
test('Mentions SDK repository/session retirement blocks late reads and stale operation dispatch; replacements have distinct ownership',async()=>{
 const {wire,client,context,repository}=await setup();const replacement=createSdkMentionsRepository({client,context,fetch:wire.fetcher});assert.notEqual(repository.contextKey,replacement.contextKey);repository.retire();await assert.rejects(repository.update!(identity,input(wire),signal()),MentionSaveRejected);await replacement.host(signal());retireSdkMentionsSession(client);await assert.rejects(replacement.host(signal()));assert.equal(writes(wire).length,0);
});

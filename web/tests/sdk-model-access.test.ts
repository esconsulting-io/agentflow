import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createSdkModelAccessRepository} from '../src/lib/sdk-model-access-repository.ts';
import {ModelAccessReadError,ModelAccessWriteError} from '../src/lib/model-access-repository.ts';
import {modelAccessSdkWire} from './fixtures/sdk-model-access-api.ts';
const signal=()=>new AbortController().signal;
const writes=(wire:ReturnType<typeof modelAccessSdkWire>)=>wire.calls.filter(call=>call.method!=='GET'&&!call.path.endsWith('/test-key')&&!call.path.endsWith('/discover'));
function setup(){const wire=modelAccessSdkWire(),client=fixtureSession({endpoint:'https://sdk.example.invalid',strategy:{headers:async()=>({Authorization:'Bearer fixture-sdk-adapter'}),refresh:async()=>{}},extra_headers:{'X-AgentFlow-Scope-Provider':'old','x-agentflow-scope-type':'product','x-agentflow-scope-id':'old-product','x-agentflow-scope-path':'[]'} });return{wire,client,repository:createSdkModelAccessRepository({client,fetch:wire.fetcher})};}

test('SDK model host uses validated server identity and admin access; Model requests carry no selected scope',async()=>{
 const {wire,repository}=setup();const host=await repository.host(signal());assert.equal(host.tenantId,'sdk-tenant-a');assert.equal(host.canManageTenant,true);assert.equal(host.state,'ready');assert(host.clientEpoch.trim());
 const config=await repository.readConfigurations(signal()),catalog=await repository.readModelOptions(signal());assert.equal(config.configurations[0].key_last_four,'FAKE');assert(catalog.byo_credential_models.some(value=>value.category==='embedding'));
 assert(wire.calls.every(call=>call.authenticated&&Object.keys(call.scopeHeaders).length===0));assert.equal(writes(wire).length,0);
});

test('SDK malformed wire data is rejected before the installed parser synthesizes valid-looking defaults',async()=>{
 const {wire,repository}=setup();wire.malformed.add('GET /api/v1/llm/config');await assert.rejects(repository.host(signal()));
 wire.malformed.clear();await repository.host(signal());wire.malformed.add('GET /api/v1/llm/config/model-options');await assert.rejects(repository.readModelOptions(signal()),ModelAccessReadError);assert.equal(writes(wire).length,0);
 wire.malformed.clear();const absent=await repository.readConfigurations(signal());assert.equal('default_decision_model' in absent,false);assert.equal('available_decision_models' in absent,false);
 Object.assign(wire.state().config,{default_decision_model:'openai/chat-a',available_decision_models:['openai/chat-a']});const present=await repository.readConfigurations(signal());assert.equal(present.default_decision_model,'openai/chat-a');assert.deepEqual(present.available_decision_models,['openai/chat-a']);
 Object.assign(wire.state().config,{available_decision_models:'openai/chat-a'});await assert.rejects(repository.readConfigurations(signal()),ModelAccessReadError);
 Object.assign(wire.state().config,{available_decision_models:[],default_decision_model:7});await assert.rejects(repository.readConfigurations(signal()),ModelAccessReadError);
});

test('SDK source acknowledgement followed by403 is unknown and cannot be classified as a rejected PUT',async()=>{
 const {wire,repository}=setup();await repository.host(signal());wire.outcomes.set('source','readback-failed');wire.setSourceReadbackStatus(403);
 await assert.rejects(repository.setSource!('byo',signal()),value=>value instanceof ModelAccessWriteError&&value.outcome==='unconfirmed');
 assert.equal(wire.state().config.mode,'byo');assert.equal(writes(wire).filter(call=>call.path.endsWith('/mode')).length,1);
 wire.failures.clear();assert.equal((await repository.readConfigurations(signal())).mode,'byo');assert.equal(writes(wire).length,1);
});

test('SDK pre-apply rejection and applied lost response stay distinct and neither automatically repeats a write',async()=>{
 const {wire,repository}=setup();await repository.host(signal());wire.failures.set('PUT /api/v1/llm/config/embedding-availability',422);
 await assert.rejects(repository.setEmbedding!({enabled_embedding_models:['openai/text-embedding-3-large']},signal()),value=>value instanceof ModelAccessWriteError&&value.outcome==='rejected');assert.deepEqual(wire.state().config.enabled_embedding_models,['openai/text-embedding-3-small']);
 wire.failures.clear();wire.outcomes.set('embedding','lost-after');await assert.rejects(repository.setEmbedding!({enabled_embedding_models:['openai/text-embedding-3-large']},signal()),value=>value instanceof ModelAccessWriteError&&value.outcome==='unconfirmed');assert.deepEqual(wire.state().config.enabled_embedding_models,['openai/text-embedding-3-large']);assert.equal(writes(wire).length,2);
});

test('SDK writes recheck authorization and publish trusted revocation before stale UI can send credentials',async()=>{
 const {wire,repository}=setup();await repository.host(signal());const facts:any[]=[];const unsubscribe=repository.subscribeHost!(value=>facts.push(value));wire.identity.admin=false;
 await assert.rejects(repository.saveProvider!({provider:'openai',api_key:'fixture-only-stale-ui-key',allowed_models:['openai/chat-a']},signal()),value=>value instanceof ModelAccessWriteError&&value.outcome==='rejected');
 assert.equal(facts.at(-1)?.canManageTenant,false);assert.equal(writes(wire).length,0);unsubscribe();await assert.rejects(repository.readConfigurations(signal()),value=>value instanceof ModelAccessReadError&&value.reason==='denied');
});

test('SDK tenant change publishes the new host but refuses the former tenant action before any mutation',async()=>{
 const {wire,repository}=setup();await repository.host(signal());const facts:any[]=[];repository.subscribeHost!(value=>facts.push(value));wire.identity.tenant='sdk-tenant-b';wire.identity.user='sdk-user-b';
 await assert.rejects(repository.setEmbedding!({enabled_embedding_models:['openai/text-embedding-3-large']},signal()),ModelAccessWriteError);assert.equal(facts.at(-1)?.tenantId,'sdk-tenant-b');assert.equal(writes(wire).length,0);
 const accepted=await repository.host(signal());assert.equal(accepted.tenantId,'sdk-tenant-b');assert.equal((await repository.readConfigurations(signal())).mode,'platform');
});

test('SDK metadata projection and omitted fields preserve independent settings without retaining credentials',async()=>{
 const {wire,repository}=setup();await repository.host(signal());const before=wire.state().inspect(),key='fixture-only-replacement-key';
 const ack=await repository.saveProvider!({provider:'openai',api_key:key,allowed_models:['openai/chat-a']},signal());assert.equal(JSON.stringify(ack).includes(key),false);assert.equal(ack.has_custom_key,true);
 const payload=writes(wire)[0].body;assert.equal('model_preferences' in payload,false);assert.equal('default_models' in payload,false);assert.equal(payload.api_key,'[redacted]');
 const saved=await repository.readConfigurations(signal());assert.equal(JSON.stringify(saved).includes(key),false);assert.equal(saved.mode,before.mode);assert.deepEqual(saved.helper_models,before.helper_models);assert.deepEqual(saved.enabled_embedding_models,before.enabled_embedding_models);assert.deepEqual(saved.enabled_models,before.enabled_models);
});

test('SDK caller cancellation reaches the HTTP boundary and an already-aborted call performs no request',async()=>{
 const {wire,repository}=setup();const aborted=new AbortController();aborted.abort();await assert.rejects(repository.host(aborted.signal));assert.equal(wire.calls.length,0);
 const current=new AbortController();wire.setBefore(async()=>current.abort());await assert.rejects(repository.host(current.signal));assert.equal(current.signal.aborted,true);assert.equal(writes(wire).length,0);
});

test('SDK source PUT and its internal readback keep the captured identity when the next token changes',async()=>{
 const wire=modelAccessSdkWire();let token='a';
 const fetcher:typeof fetch=async(input,init)=>{const tenant=new Headers(init?.headers).get('authorization')?.endsWith('b')?'b':'a';wire.identity.tenant=`sdk-tenant-${tenant}`;wire.identity.user=`sdk-user-${tenant}`;return wire.fetcher(input,init);};
 const client=fixtureSession({endpoint:'https://sdk.example.invalid',strategy:{headers:async()=>({Authorization:`Bearer fixture-${token}`}),refresh:async()=>{token='b';}} });
 const repository=createSdkModelAccessRepository({client,fetch:fetcher});await repository.host(signal());wire.setBefore(async call=>{if(call.method==='PUT')token='b';});
 assert.equal((await repository.setSource!('byo',signal())).mode,'byo');assert(wire.calls.every(call=>call.tenant==='sdk-tenant-a'));assert.equal(wire.state('sdk-tenant-b').config.mode,'platform');
 wire.setBefore(null);assert.equal((await repository.host(signal())).tenantId,'sdk-tenant-b');
});

test('SDK401 cannot replay a mutation under a newly available identity',async()=>{
 const wire=modelAccessSdkWire();let token='a',attempts=0;
 const fetcher:typeof fetch=async(input,init)=>{if(init?.method==='PUT'){attempts++;token='b';return Response.json({detail:'Synthetic expired user'},{status:401});}return wire.fetcher(input,init);};
 const client=fixtureSession({endpoint:'https://sdk.example.invalid',strategy:{headers:async()=>({Authorization:`Bearer fixture-${token}`}),refresh:async()=>{token='b';}} });
 const repository=createSdkModelAccessRepository({client,fetch:fetcher});await repository.host(signal());await assert.rejects(repository.setSource!('byo',signal()));
 assert.equal(attempts,1);assert.equal(wire.state().config.mode,'platform');
});

test('SDK raw catalog rejects missing required availability facts and accepts an omitted optional provider-access fact',async()=>{
 const {wire,client}=setup();let missingRequired=false;
 const fetcher:typeof fetch=async(input,init)=>{const response=await wire.fetcher(input,init);const path=new URL(String(input)).pathname;if(path.endsWith('/model-options')){const data=await response.json();for(const model of data.agentflow_catalog_models){delete model.provider_accessible;if(missingRequired)delete model.available;model.api_key='fixture-only-unexpected-server-field';}return Response.json(data);}return response;};
 const repository=createSdkModelAccessRepository({client,fetch:fetcher});await repository.host(signal());const catalog=await repository.readModelOptions(signal());
 assert.equal(catalog.agentflow_catalog_models[0].provider_accessible,null);assert.equal(JSON.stringify(catalog).includes('fixture-only-unexpected-server-field'),false);missingRequired=true;
 await assert.rejects(repository.readModelOptions(signal()),ModelAccessReadError);
});

test('SDK concurrent host refresh cannot redirect an older action to the newly accepted tenant',async()=>{
 const {wire,repository}=setup();await repository.host(signal());wire.identity.tenant='sdk-tenant-b';wire.identity.user='sdk-user-b';
 let enter!:()=>void,release!:()=>void,held=false;const entered=new Promise<void>(resolve=>{enter=resolve;}),gate=new Promise<void>(resolve=>{release=resolve;});
 wire.setBefore(async call=>{if(!held&&call.method==='GET'&&call.path==='/api/v1/llm/config'){held=true;enter();await gate;}});
 const pending=repository.setEmbedding!({enabled_embedding_models:['openai/text-embedding-3-large']},signal());
 await entered;assert.equal((await repository.host(signal())).tenantId,'sdk-tenant-b');release();
 await assert.rejects(pending,ModelAccessWriteError);assert.equal(writes(wire).length,0);assert.deepEqual(wire.state('sdk-tenant-b').config.enabled_embedding_models,['openai/text-embedding-3-small']);
});

test('SDK late host response cannot replace a newer verified tenant or emit stale authorization facts',async()=>{
 const wire=modelAccessSdkWire();let token='a';
 const fetcher:typeof fetch=async(input,init)=>{const owner=new Headers(init?.headers).get('authorization')?.endsWith('b')?'b':'a';wire.identity.tenant=`sdk-tenant-${owner}`;wire.identity.user=`sdk-user-${owner}`;return wire.fetcher(input,init);};
 const client=fixtureSession({endpoint:'https://sdk.example.invalid',strategy:{headers:async()=>({Authorization:`Bearer fixture-${token}`}),refresh:async()=>{}} });
 const repository=createSdkModelAccessRepository({client,fetch:fetcher});await repository.host(signal());
 let enter!:()=>void,release!:()=>void,held=false;const entered=new Promise<void>(resolve=>{enter=resolve;}),gate=new Promise<void>(resolve=>{release=resolve;});
 wire.setBefore(async call=>{if(!held&&call.path==='/api/v1/settings'){held=true;enter();await gate;}});
 const facts:any[]=[];repository.subscribeHost(value=>facts.push(value));const stale=repository.host(signal());
 await entered;token='b';assert.equal((await repository.host(signal())).tenantId,'sdk-tenant-b');release();
 await assert.rejects(stale,ModelAccessReadError);assert.equal(facts.at(-1)?.tenantId,'sdk-tenant-b');
});

test('SDK failed credential probes return fixed safe diagnostics even when the provider echoes the replacement',async()=>{
 const {wire,client}=setup(),key='fixture-only-echoed-replacement';
 const fetcher:typeof fetch=async(input,init)=>{const response=await wire.fetcher(input,init);return String(input).endsWith('/test-key')?Response.json({valid:false,error:`Provider rejected ${key}`,tested_models:['openai/chat-a']}):response;};
 const repository=createSdkModelAccessRepository({client,fetch:fetcher});await repository.host(signal());const before=wire.state().inspect();
 const result=await repository.testCredentials!({provider:'openai',api_key:key,models:['openai/chat-a']},signal());
 assert.equal(result.valid,false);assert.equal(JSON.stringify(result).includes(key),false);assert.equal(result.error,'Credentials could not be verified.');assert.deepEqual(wire.state().inspect(),before);assert.equal(writes(wire).length,0);
});

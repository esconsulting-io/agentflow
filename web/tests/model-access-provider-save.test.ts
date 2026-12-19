import test from 'node:test';
import assert from 'node:assert/strict';
import {ref,shallowRef} from 'vue';
import {createModelProviderSave,providerSaveCoverage} from '../src/lib/model-access-provider-save.ts';
import {ModelAccessWriteError} from '../src/lib/model-access-repository.ts';
import type {ModelAccessRepository} from '../src/lib/model-access-repository.ts';
import type {ModelAccessConfiguration} from '../src/lib/model-access.ts';
import type {LLMProviderConfiguration} from '../src/lib/responses/models.ts';
import type {ModelProviderDraft} from '../src/lib/model-access-provider-draft.ts';
import {modelAccessApi} from './fixtures/model-access-api.ts';
function deferred<T>(){let resolve!:(value:T)=>void;const promise=new Promise<T>(r=>resolve=r);return{promise,resolve};}
function draft(config:ModelAccessConfiguration):ModelProviderDraft{return{provider:'openai',name:'OpenAI',saved:structuredClone(config.configurations[0]!),allowed:['openai/chat-a','openai/text-embedding-3-small'],authMode:'api_key',region:'',apiKey:'fixture-replacement',accessKeyId:'',secretAccessKey:'',sessionToken:'',query:'',revision:1};}
function harness(repository:ModelAccessRepository){const api=modelAccessApi(),config=shallowRef(api.inspect()),value=shallowRef(draft(config.value)),dirty=ref(true),context=ref('tenant-a/client-a'),accepted:string[]=[];const owner=createModelProviderSave({draft:()=>value.value,dirty:()=>dirty.value,models:()=>[...api.catalog.agentflow_catalog_models,...api.catalog.byo_credential_models].filter(m=>m.provider==='openai'),config:()=>config.value,catalog:()=>api.catalog,repository:()=>repository,contextKey:()=>context.value,canManage:()=>true,tenantMode:()=>true,available:()=>true,blocked:()=>false,beforeSave(){},accept(snapshot){config.value=snapshot;accepted.push(snapshot.configurations[0]!.uuid);},hydrate(){value.value=draft(config.value);value.value.apiKey='';dirty.value=false;}});return{owner,config,value,context,accepted};}
test('a late acknowledgement cannot poison another tenant’s acknowledged readback',async()=>{
 const api=modelAccessApi(),first=deferred<typeof api.config.configurations[number]>(),read=deferred<ModelAccessConfiguration>(),readStarted=deferred<void>();let calls=0;
 const snapshot=api.inspect();snapshot.configurations[0]!.uuid='fixture-tenant-b-provider';
 const repository:ModelAccessRepository={mode:'demo',async host(){throw new Error('Not used');},async readModelOptions(){return api.catalog;},async readConfigurations(){readStarted.resolve();return read.promise;},async saveProvider(){calls++;return calls===1?first.promise as Promise<LLMProviderConfiguration>:structuredClone(snapshot.configurations[0]!) as LLMProviderConfiguration;}};
 const h=harness(repository),old=h.owner.save();h.context.value='tenant-b/client-b';h.config.value=snapshot;h.value.value=draft(snapshot);const current=h.owner.save();await readStarted.promise;first.resolve(api.config.configurations[0]!);await old;read.resolve(snapshot);await current;assert.deepEqual(h.accepted,['fixture-tenant-b-provider']);assert.equal(h.owner.view.value.status,'Provider saved.');assert.equal(h.owner.view.value.uncertain,false);h.owner.dispose();
});
test('an applied write with no acknowledgement stays unconfirmed after a safe-metadata read',async()=>{
 const api=modelAccessApi(),snapshot=api.inspect();snapshot.configurations[0]!.key_last_four='DIFF';let writes=0;
 const repository:ModelAccessRepository={mode:'demo',async host(){throw new Error('Not used');},async readModelOptions(){return api.catalog;},async readConfigurations(){return structuredClone(snapshot);},async saveProvider(){writes++;throw new ModelAccessWriteError('unconfirmed');}};
 const h=harness(repository);await h.owner.save();assert.equal(h.owner.view.value.uncertain,true);await h.owner.save();assert.equal(writes,1);await h.owner.reconcile();assert.equal(h.owner.view.value.uncertain,true);assert.equal(h.owner.view.value.reviewReady,true);assert.equal(h.owner.view.value.status,null);h.owner.review();assert.match(h.owner.view.value.status!,/remains unconfirmed/);assert.equal(h.value.value.apiKey,'');assert.equal(h.owner.view.value.canSave,false);assert.equal(writes,1);h.owner.dispose();
});
test('projected persisted-BYO coverage counts saved keyed providers and permits platform setup',()=>{
 const api=modelAccessApi();api.config.mode='byo';api.config.configurations.push({uuid:'fixture-unkeyed',provider:'anthropic',provider_type:'llm',has_custom_key:false,allowed_models:['anthropic/chat-b'],key_last_four:null,auth_mode:'api_key',aws_region:null,is_active:true});const embedding=['openai/text-embedding-3-small'];assert.equal(providerSaveCoverage(api.config,api.catalog,'openai',embedding),'Keep at least one allowed chat model.');api.config.configurations[1]!.has_custom_key=true;assert.equal(providerSaveCoverage(api.config,api.catalog,'openai',embedding),null);api.config.configurations[1]!.provider_type='external';assert.equal(providerSaveCoverage(api.config,api.catalog,'openai',embedding),'Keep at least one allowed chat model.');api.config.mode='platform';assert.equal(providerSaveCoverage(api.config,api.catalog,'openai',embedding),null);
});

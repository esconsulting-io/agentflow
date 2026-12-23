import test from 'node:test';
import assert from 'node:assert/strict';
import {ref,shallowRef} from 'vue';
import {createModelAccessEmbedding} from '../src/lib/model-access-embedding.ts';
import {ModelAccessWriteError} from '../src/lib/model-access-repository.ts';
import type {ModelAccessRepository} from '../src/lib/model-access-repository.ts';
import {modelAccessApi} from './fixtures/model-access-api.ts';
import type {LlmAdminModelOptions} from '../src/lib/responses/models.ts';
function deferred<T>(){let resolve!:(value:T)=>void;const promise=new Promise<T>(r=>resolve=r);return{promise,resolve};}
test('embedding availability is independent of platform credential-access flags',()=>{const h=harness(async()=>h.api.inspect()),next=structuredClone(h.api.catalog);next.agentflow_catalog_models.find(m=>m.id==='openai/text-embedding-3-large')!.provider_accessible=false;next.agentflow_catalog_models.find(m=>m.id==='openai/text-embedding-3-small')!.provider_accessible=null;h.catalog.value=next;assert.equal(h.owner.view.value.choices.some(m=>m.id==='openai/text-embedding-3-large'),true);assert.equal(h.owner.view.value.choices.some(m=>m.id==='openai/text-embedding-3-small'),true);h.owner.choose('openai/text-embedding-3-large');assert.equal(h.owner.view.value.canSave,true);h.owner.dispose();});
function harness(write:ModelAccessRepository['setEmbedding']){const api=modelAccessApi(),config=shallowRef(api.inspect()),catalog=shallowRef(api.read('catalog') as LlmAdminModelOptions),context=ref('tenant-a/client-a');let reads=0;const repository:ModelAccessRepository={mode:'demo',async host(){throw Error('Unused');},async readModelOptions(){return api.catalog;},async readConfigurations(){reads++;return api.inspect();},setEmbedding:write};const owner=createModelAccessEmbedding({config:()=>config.value,catalog:()=>catalog.value,repository:()=>repository,contextKey:()=>context.value,canManage:()=>true,available:()=>true,blocked:()=>false,accept:value=>config.value=value});return{api,config,catalog,context,owner,get reads(){return reads;}};}
test('embedding choices follow the saved credential mode even when provider availability differs',()=>{
 const h=harness(async()=>h.api.inspect()),catalog=structuredClone(h.api.catalog);
 const small='openai/text-embedding-3-small',large='openai/text-embedding-3-large';
 catalog.agentflow_catalog_models.find(m=>m.id===small)!.available=false;
 catalog.byo_credential_models.find(m=>m.id===large)!.available=false;
 h.catalog.value=catalog;
 assert.deepEqual(h.owner.view.value.choices.map(m=>m.id),[large]);
 assert.equal(h.owner.view.value.invalid,true);
 h.config.value={...h.config.value,mode:'byo'};
 assert.deepEqual(h.owner.view.value.choices.map(m=>m.id),[small]);
 assert.equal(h.owner.view.value.invalid,false);
 h.owner.dispose();
});
test('a selected embedding disappearing from a refreshed catalogue stays identifiable and cannot be submitted',async()=>{let writes=0;const h=harness(async()=>{writes++;return h.api.inspect();});h.owner.choose('openai/text-embedding-3-large');const next=structuredClone(h.api.catalog);next.agentflow_catalog_models=next.agentflow_catalog_models.filter(m=>m.id!=='openai/text-embedding-3-large');h.catalog.value=next;assert.equal(h.owner.view.value.selected,'openai/text-embedding-3-large');assert.equal(h.owner.view.value.label,'openai/text-embedding-3-large');assert.equal(h.owner.view.value.invalid,true);await h.owner.save();assert.equal(writes,0);h.owner.dispose();});
test('a late embedding acknowledgement from another client generation cannot read or accept current settings',async()=>{const pending=deferred<ReturnType<ReturnType<typeof modelAccessApi>['inspect']>>(),h=harness(()=>pending.promise);h.owner.choose('openai/text-embedding-3-large');const action=h.owner.save();h.context.value='tenant-b/client-b';const next=h.api.inspect();next.enabled_embedding_models=['tenant-b/embedding'];h.config.value=next;pending.resolve(h.api.inspect());await action;assert.equal(h.reads,0);assert.deepEqual(h.config.value.enabled_embedding_models,['tenant-b/embedding']);assert.equal(h.owner.view.value.status,null);assert.equal(h.owner.dirty.value,false);h.owner.dispose();});
test('a possibly applied embedding write only clears through independent matching readback',async()=>{let writes=0,h:ReturnType<typeof harness>;h=harness(async payload=>{writes++;h.api.config.enabled_embedding_models=[...payload.enabled_embedding_models];throw new ModelAccessWriteError('unconfirmed');});h.owner.choose('openai/text-embedding-3-large');await h.owner.save();assert.equal(h.owner.uncertain.value,true);await h.owner.save();assert.equal(writes,1);await h.owner.reconcile();assert.equal(h.reads,1);assert.equal(h.owner.uncertain.value,false);assert.equal(h.owner.dirty.value,false);assert.equal(h.owner.view.value.status,'Embedding model saved.');h.owner.dispose();});

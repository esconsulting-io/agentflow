import test from 'node:test';
import assert from 'node:assert/strict';
import {ref,shallowRef} from 'vue';
import {createModelAccessAvailability} from '../src/lib/model-access-availability.ts';
import {ModelAccessWriteError} from '../src/lib/model-access-repository.ts';
import type {ModelAccessRepository} from '../src/lib/model-access-repository.ts';
import {modelAccessApi} from './fixtures/model-access-api.ts';
function deferred<T>(){let resolve!:(value:T)=>void;const promise=new Promise<T>(r=>resolve=r);return{promise,resolve};}
function harness(write:ModelAccessRepository['setAvailability']){const api=modelAccessApi(),config=shallowRef(api.inspect()),context=ref('tenant-a/client-a');let reads=0;const repository:ModelAccessRepository={mode:'demo',async host(){throw new Error('Unused');},async readModelOptions(){return api.catalog;},async readConfigurations(){reads++;return api.inspect();},setAvailability:write};const owner=createModelAccessAvailability({config:()=>config.value,catalog:()=>api.catalog,repository:()=>repository,contextKey:()=>context.value,canManage:()=>true,platformMode:()=>true,available:()=>true,blocked:()=>false,accept:value=>config.value=value});return{api,config,context,owner,get reads(){return reads;}};}
test('toggling back to the previous saved value while an earlier write is pending restores latest intent',async()=>{const first=deferred<void>(),sent:unknown[]=[];let h:ReturnType<typeof harness>;h=harness(async payload=>{sent.push(structuredClone(payload));if(sent.length===1)await first.promise;h.api.config.disabled_providers=[...payload.disabled_providers];h.api.config.enabled_models=[...payload.enabled_models];return h.api.inspect();});const before=h.api.inspect().enabled_models;h.owner.model('openai/chat-a',false);h.owner.model('openai/chat-a',true);assert.equal(h.owner.busy.value,true);assert.equal(sent.length,1);first.resolve();await h.owner.retry();await new Promise<void>(resolve=>setImmediate(resolve));assert.equal(sent.length,2);assert.deepEqual(h.api.inspect().enabled_models.slice().sort(),before.slice().sort());assert.equal(h.owner.dirty.value,false);assert.equal(h.owner.view.value.status,'Availability saved.');h.owner.dispose();});
test('a former context completion cannot accept its policy or dispatch a queued successor',async()=>{const first=deferred<void>();let writes=0,h:ReturnType<typeof harness>;h=harness(async()=>{writes++;await first.promise;return h.api.inspect();});h.owner.model('openai/chat-a',false);h.owner.provider('anthropic',false);h.context.value='tenant-b/client-b';const next=h.api.inspect();next.enabled_models=['tenant-b/chat'];h.config.value=next;first.resolve();await new Promise<void>(resolve=>setImmediate(resolve));assert.equal(writes,1);assert.equal(h.reads,1);assert.deepEqual(h.config.value.enabled_models,['tenant-b/chat']);assert.equal(h.owner.dirty.value,false);assert.equal(h.owner.view.value.status,null);h.owner.dispose();});
test('an unknown outcome freezes resubmission until independent saved-state reconciliation',async()=>{let writes=0,h:ReturnType<typeof harness>;h=harness(async payload=>{writes++;h.api.config.disabled_providers=[...payload.disabled_providers];h.api.config.enabled_models=[...payload.enabled_models];throw new ModelAccessWriteError('unconfirmed');});h.owner.model('openai/chat-a',false);await new Promise<void>(resolve=>setImmediate(resolve));assert.equal(h.owner.uncertain.value,true);await h.owner.retry();h.owner.provider('anthropic',false);assert.equal(writes,1);await h.owner.reconcile();assert.equal(h.owner.uncertain.value,false);assert.equal(h.owner.dirty.value,false);assert.equal(h.owner.view.value.status,'Availability saved.');assert.equal(writes,1);assert.equal(h.reads,1);h.owner.dispose();});

test('provider saves and rejected-write retries retain unavailable saved IDs without changing other settings',async()=>{
 let reject=true,h:ReturnType<typeof harness>;const sent:unknown[]=[];
 h=harness(async payload=>{
  sent.push(structuredClone(payload));if(reject)throw new ModelAccessWriteError('rejected');
  h.api.config.disabled_providers=[...payload.disabled_providers];h.api.config.enabled_models=[...payload.enabled_models];
  h.api.config.available_chat_models=h.api.catalog.agentflow_catalog_models.filter(m=>m.category==='chat'&&m.available&&m.provider_accessible&&!payload.disabled_providers.includes(m.provider)&&payload.enabled_models.includes(m.id)).map(m=>m.id);
  return h.api.inspect();
 });
 h.api.config.enabled_models.push('openai/retired-id');h.config.value=h.api.inspect();const before=h.api.inspect();
 h.owner.provider('anthropic',false);await new Promise<void>(resolve=>setImmediate(resolve));
 assert.equal(sent.length,1,'an unavailable retained ID must not block an unrelated provider save');
 assert.match(h.owner.view.value.error??'',/Couldn’t save availability/);assert.equal(h.owner.dirty.value,true);
 reject=false;await h.owner.retry();
 assert.equal(h.owner.view.value.status,'Availability saved.');assert.deepEqual(h.api.inspect().enabled_models.slice().sort(),before.enabled_models.slice().sort());
 assert.deepEqual(h.api.inspect().available_chat_models,['openai/chat-a']);assert.deepEqual(h.owner.view.value.unsupported.map(item=>item.id),['openai/retired-id']);
 h.owner.provider('anthropic',true);await new Promise<void>(resolve=>setImmediate(resolve));
 const after=h.api.inspect();assert.deepEqual({...after,enabled_models:after.enabled_models.slice().sort()},{...before,enabled_models:before.enabled_models.slice().sort()});assert.equal(h.owner.dirty.value,false);h.owner.dispose();
});

test('a newly selected model that becomes unavailable while queued cannot be saved or retried as retained',async()=>{
 const first=deferred<void>();let h:ReturnType<typeof harness>;const sent:{disabled_providers:string[];enabled_models:string[]}[]=[];
 h=harness(async payload=>{sent.push(structuredClone(payload));await first.promise;h.api.config.disabled_providers=[...payload.disabled_providers];h.api.config.enabled_models=[...payload.enabled_models];return h.api.inspect();});
 const before=h.api.inspect().enabled_models.slice().sort();h.owner.provider('anthropic',false);h.owner.model('openai/chat-vision',true);
 h.api.catalog.agentflow_catalog_models.find(m=>m.id==='openai/chat-vision')!.available=false;
 first.resolve();await new Promise<void>(resolve=>setImmediate(resolve));await h.owner.retry();
 assert.equal(sent.length,1,'only the earlier provider change may reach persistence');assert.deepEqual(h.api.inspect().enabled_models.slice().sort(),before);
 assert.equal(h.owner.dirty.value,true);assert.equal(h.owner.view.value.status,null);assert.ok(h.owner.view.value.error);
 assert.deepEqual(h.owner.view.value.unsupported.map(item=>item.id),['openai/chat-vision']);assert.equal(h.owner.view.value.hasBlockingSelections,true);h.owner.dispose();
});

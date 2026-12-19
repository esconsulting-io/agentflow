import test from 'node:test';
import assert from 'node:assert/strict';
import {shallowRef} from 'vue';
import {createModelProviderDraft} from '../src/lib/model-access-provider-draft.ts';
import {modelAccessApi} from './fixtures/model-access-api.ts';
import type {LlmAdminModelOptions} from '../src/lib/responses/models.ts';

test('a background catalogue change retains the saved baseline until an unavailable selection is deliberately removed',()=>{
 const api=modelAccessApi(),config=shallowRef(api.inspect()),catalog=shallowRef(api.read('catalog') as LlmAdminModelOptions);
 const owner=createModelProviderDraft({config:()=>config.value,catalog:()=>catalog.value,canEdit:()=>true});owner.open('openai');assert.equal(owner.dirty.value,false);
 owner.toggle('openai/chat-vision',true);assert.equal(owner.dirty.value,true);
 const next=structuredClone(api.catalog);next.byo_credential_models=next.byo_credential_models.filter(m=>m.id!=='openai/text-embedding-3-small');catalog.value=next;owner.refreshSaved(true);
 owner.toggle('openai/chat-vision',false);assert.equal(owner.dirty.value,false);assert(owner.value.value?.allowed.includes('openai/text-embedding-3-small'));
 owner.toggle('openai/text-embedding-3-small',false);assert.equal(owner.dirty.value,true);assert.equal(owner.value.value?.allowed.includes('openai/text-embedding-3-small'),false);assert.equal(owner.value.value?.apiKey,'');owner.clear();
});

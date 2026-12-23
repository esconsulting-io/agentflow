import test from 'node:test';
import assert from 'node:assert/strict';
import {tenantSourceReadiness} from '../src/lib/model-access-source.ts';
import {createModelProviderDraft} from '../src/lib/model-access-provider-draft.ts';
import {providerSaveCoverage} from '../src/lib/model-access-provider-save.ts';
import {providerRemoveCoverage} from '../src/lib/model-access-provider-remove.ts';
import {modelAccessApi} from './fixtures/model-access-api.ts';

function setup(){const api=modelAccessApi();api.config.mode='byo';api.config.configurations[0]!.allowed_models=['openai/chat-a'];api.config.allowed_models=['openai/chat-a'];return api;}

test('tenant embedding policy uses selected embedding and its key instead of provider allowlist',()=>{
 const api=setup();assert.deepEqual(tenantSourceReadiness(api.config,api.catalog,'tenant-selection'),[]);
 api.config.enabled_embedding_models=[];assert.equal(tenantSourceReadiness(api.config,api.catalog,'tenant-selection').length,1);
 api.config.enabled_embedding_models=['openai/text-embedding-3-small'];api.config.configurations[0]!.has_custom_key=false;
 assert.ok(tenantSourceReadiness(api.config,api.catalog,'tenant-selection').some(message=>message.includes('embedding')));
});

test('platform-only embeddings cannot satisfy BYO coverage, but a replacement key can restore access',()=>{
 const api=setup();
 const model=api.catalog.byo_credential_models.find(m=>m.id==='openai/text-embedding-3-small')!;
 model.available=false;
 assert.equal(providerSaveCoverage(api.config,api.catalog,'openai',['openai/chat-a'],'tenant-selection'),null);
 api.catalog.byo_credential_models=api.catalog.byo_credential_models.filter(m=>m!==model);
 assert.ok(tenantSourceReadiness(api.config,api.catalog,'tenant-selection').some(message=>message.includes('embedding')));
});

test('provider edit retains separate embedding coverage without sending an embedding allowlist',()=>{
 const api=setup();assert.equal(providerSaveCoverage(api.config,api.catalog,'openai',['openai/chat-a'],'tenant-selection'),null);
 const draft=createModelProviderDraft({config:()=>api.config,catalog:()=>api.catalog,canEdit:()=>true,embeddingPolicy:()=> 'tenant-selection'});draft.open('openai');
 assert.ok(draft.models.value.length);assert.equal(draft.models.value.some(model=>model.category==='embedding'),false);
 assert.deepEqual(draft.value.value!.allowed,['openai/chat-a']);assert.deepEqual(api.config.enabled_embedding_models,['openai/text-embedding-3-small']);draft.clear();
});

test('removal protects the key backing the tenant embedding selection',()=>{
 const api=setup();api.config.configurations.push({...api.config.configurations[0]!,uuid:'fixture-anthropic-extra',provider:'anthropic',allowed_models:['anthropic/chat-b']});
 assert.equal(providerRemoveCoverage(api.config,api.catalog,'fixture-anthropic-extra','tenant-selection'),null);
 assert.ok(providerRemoveCoverage(api.config,api.catalog,'fixture-openai-a','tenant-selection')?.includes('embedding'));
});

import assert from 'node:assert/strict';
import {test} from 'node:test';
import {knowledgeBaseContextLabel,knowledgeBasesContextKey} from '../src/lib/knowledge-bases.ts';
import {sdkApiFixture} from './fixtures/sdk-agents-api.ts';
import {hierarchy} from './fixtures/sdk-scope-directory.ts';

test('operation target labels retain the full provider and scope ancestry',()=>{
  const api=sdkApiFixture(),scopes=hierarchy(api),context={provider:scopes.provider,path:api.scopePaths.get(scopes.tier1.value)!};
  assert.equal(knowledgeBaseContextLabel(context),'Standalone / Connected product / Support / Tier 1');
});

test('workspace identity distinguishes providers and full ancestry even when target IDs or display names coincide',()=>{
  const api=sdkApiFixture(),scopes=hierarchy(api),context={provider:scopes.provider,path:api.scopePaths.get(scopes.tier1.value)!},key=knowledgeBasesContextKey(context);
  const relabeled=structuredClone(context);relabeled.path.segments[0].display_name='Renamed product';
  assert.equal(knowledgeBasesContextKey(relabeled),key);
  const reparented=structuredClone(context);reparented.path.path[0].scope_id=scopes.second.value;
  assert.notEqual(knowledgeBasesContextKey(reparented),key);
  assert.notEqual(knowledgeBasesContextKey({...context,provider:{...context.provider,provider_id:'alternate'}}),key);
});

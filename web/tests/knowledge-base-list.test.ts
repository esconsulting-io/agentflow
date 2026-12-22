import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createSdkKnowledgeBasesRepository } from '../src/lib/sdk-knowledge-bases-repository.ts';
import { sdkApiFixture } from './fixtures/sdk-agents-api.ts';
import { fixtureSession } from './fixtures/workspace-session.ts';

test('the Knowledge Bases page lists every record, asking for unavailable ones on each page', async () => {
  const api = sdkApiFixture(), id = (index: number) => `b1000000-0000-4000-8000-${String(index).padStart(12, '0')}`;
  for (let index = 0; index < 230; index++) api.knowledgeBases.push({ id: id(index), name: `Base ${index + 1}`, available: index !== 150 });
  const client = fixtureSession({ endpoint: 'https://sdk.example.invalid', strategy: { headers: async () => ({ Authorization: 'Bearer synthetic-sdk-test' }) } });
  const repository = createSdkKnowledgeBasesRepository({ client, providerId: 'standalone', scope: null, fetch: api.fetcher });
  const rows = await repository.list({ include_unavailable: true, signal: new AbortController().signal });
  assert.deepEqual(rows.map(row => row.id), Array.from({ length: 230 }, (_, index) => id(index)));
  const pages = api.calls.filter(call => call.path === '/api/v1/knowledge-bases').map(call => Object.fromEntries(new URLSearchParams(call.search)));
  const asked = { include_unavailable: 'true', management_view: 'false', limit: '100' };
  assert.deepEqual(pages, [asked, { ...asked, cursor: 'after-100' }, { ...asked, cursor: 'after-200' }]);
});

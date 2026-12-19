import assert from 'node:assert/strict';
import { test } from 'node:test';
import { installProjectBrief, parseProjectBrief, projectBriefDefinition } from '../src/artifacts/project-brief/definition.ts';

test('the site accepts its data contract and rejects malformed or executable payloads', () => {
  const data = { title: 'Launch', summary: 'A sample brief', milestones: [{ name: 'Review', status: 'active' }] };
  assert.deepEqual(parseProjectBrief(data), data);
  for (const invalid of ['<script>alert(1)</script>', null, { ...data, title: '' },
    { ...data, milestones: [] }, { ...data, milestones: [{ name: 'Review', status: 'execute' }] },
    { ...data, milestones: [{ title: 'Review', status: 'active' }] },
    { ...data, milestones: Array(21).fill(data.milestones[0]) }]) {
    assert.throws(() => parseProjectBrief(invalid));
  }
});

test('demo registration is tenant-bound, idempotent and refuses to replace another definition', async () => {
  let tenant = 'other', body = projectBriefDefinition.body, created = 0, existing = false;
  const client = { endpoint: 'https://demo.invalid', auth: { async headers() { return {}; }, async refresh() {} }, transport: { extra_headers: {}, timeout: 5 } };
  const send: typeof fetch = async (input, init) => {
    const req = new Request(input, init);
    const path = new URL(req.url).pathname;
    if (path === '/api/v1/settings') return Response.json({ tenant_name: tenant });
    if (path === '/api/v1/agents') return Response.json([{ id: 'main', name: 'MainAgent' }]);
    if (path === '/api/v1/artifact-types/brief') return Response.json({ id: 'brief', name: projectBriefDefinition.name, body });
    if (path === '/api/v1/agents/main/artifact-types') return Response.json([{ id: 'brief' }]);
    assert.equal(path, '/api/v1/artifact-types');
    if (req.method === 'GET') return Response.json(existing ? [{ id: 'brief' }] : []);
    assert.equal(req.method, 'POST');
    assert.deepEqual(await req.json(), { ...projectBriefDefinition, agent_ids: ['main'] });
    created++;
    return Response.json({ id: 'brief' });
  };
  await assert.rejects(installProjectBrief(client, 'esconsulting', send), /tenant identity changed/);
  assert.equal(created, 0);
  tenant = 'esconsulting';
  assert.equal(await installProjectBrief(client, 'esconsulting', send), 'brief');
  assert.equal(created, 1);
  existing = true;
  assert.equal(await installProjectBrief(client, 'esconsulting', send), 'brief');
  assert.equal(created, 1);
  tenant = 'esconsulting';
  assert.equal(await installProjectBrief(client, 'esconsulting', send), 'brief');
  assert.equal(created, 1);
  body = 'Different artifact';
  await assert.rejects(installProjectBrief(client, 'esconsulting', send), /different artifact/);
  assert.equal(created, 1);
});

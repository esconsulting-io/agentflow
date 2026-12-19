import assert from 'node:assert/strict';
import { test } from 'node:test';
import { parseSkillsDetail, skillsFileNodes, visibleSkillsFiles } from '../src/lib/skills-preview.ts';
import { createDemoSkillsRepository } from '../src/lib/demo-skills-repository.ts';
import { defaultDemoContext } from '../src/lib/demo-scope-directory.ts';

const detail = { id: 'skill-A', name: 'appointment-scheduling', description: '', source: 'User', available: false, tags: [], revision: 7, body: '# Steps\nKeep "quotes".', files: [{ path: 'references/a.md', size: 12 }] };

test('Skill preview distinguishes a file from the same-name directory and collapses only descendants', () => {
  const nodes = skillsFileNodes(['foo', 'foo/bar.md', 'references/nested/a.md']);
  assert.equal(nodes.filter(node => node.path === 'foo').length, 2);
  const visible = visibleSkillsFiles(nodes, new Set(['folder:references']));
  assert(visible.some(node => node.id === 'file:foo'));
  assert(!visible.some(node => node.path === 'foo/bar.md'));
  assert(visible.some(node => node.id === 'folder:references/nested'));
  assert(!visible.some(node => node.path === 'references/nested/a.md'));
});

test('Skill detail rejects malformed file bundles without changing the authoritative read', () => {
  const result = parseSkillsDetail(detail);
  result.files[0].path = 'changed';
  assert.equal(detail.files[0].path, 'references/a.md');
  assert.equal(result.body, detail.body);
  assert.throws(() => parseSkillsDetail({ ...detail, files: [detail.files[0], detail.files[0]] }), /Invalid skill detail/);
  assert.throws(() => parseSkillsDetail({ ...detail, body: null }), /Invalid skill detail/);
});

test('Skill detail read cannot replace the requested record with another returned identity', async t => {
  t.mock.method(globalThis, 'fetch', async () => new Response(JSON.stringify({ detail: { ...detail, id: 'skill-B' } })));
  await assert.rejects(createDemoSkillsRepository(defaultDemoContext).retrieve('skill-A', new AbortController().signal), /identity/);
});

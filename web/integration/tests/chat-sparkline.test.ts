import { expect, test } from 'vitest';
import { projectPreparedArtifact } from '../src/lib/chat-prepared-artifact.js';

test('empty saved trends explain the missing data while zero readings still plot', () => {
  const ref = { id: 'orders', type: 'sparkline', title: 'Daily orders', state: 'ready' } as const;
  const render = (values: number[]) => {
    const value = { ...ref, generating: false, content: { values } };
    const artifact = projectPreparedArtifact({ ref, value, status: 'ready' }, value, () => {});
    const host = document.createElement('div');
    artifact!.mount(host, document.createElement('div'));
    return host;
  };
  expect(render([]).querySelector('acorn-empty-state')).toMatchObject({ value: { heading: 'No trend data' } });
  expect(render([0, 0]).querySelector('acorn-structured-content-renderer')).toMatchObject({
    blocks: [{ content: { data: { value: { data: [{ values: { trend: 0 } }, { values: { trend: 0 } }] } } } }],
  });
});

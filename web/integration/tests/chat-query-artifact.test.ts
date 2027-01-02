import { expect, test } from 'vitest';
import { projectChatArtifact } from '../src/lib/live-chat-workspace-view.js';

const query = { id: 'result', type: 'warehouse_query_result', title: 'Orders' };
function project(content: unknown) {
  return projectChatArtifact({
    ref: { ...query, state: 'ready' }, status: 'ready', value: { ...query, content, generating: false },
  });
}

test('saved warehouse results use the query reader in field order, preserving typed values and limits', () => {
  const view = project({
    fields: ['total', 'active', 'details'],
    columns: [{name:'details',type_family:'variant'}, {name:'total',type_family:'numeric',scale:2}, {name:'active',type_family:'boolean'}],
    records: [{active:false, details:{items:2}, total:0}, {total:null,active:true,details:null}],
    sql_executed: 'SELECT * FROM orders LIMIT 2', truncated: true, effective_limit: 2,
  });
  if (view?.status !== 'ready' || view.body.kind !== 'prepared') throw Error('Missing query reader');
  const container = document.createElement('div');
  const dispose = view.body.mount(container, document.createElement('div'));
  expect(container.querySelector('acorn-query-reader')).toMatchObject({value:{
    columns:[{id:'total',kind:'numeric',scale:2},{id:'active',kind:'boolean'},{id:'details',kind:'json'}],
    rows:[{cells:[0,false,{kind:'json',text:'{"items":2}'}]},{cells:[null,true,null]}],
    sql:'SELECT * FROM orders LIMIT 2', truncated:true, limit:2,
  }});
  dispose();
  expect(container.childElementCount).toBe(0);
});

test('a mismatched response never selects a reader or exposes a different artifact', () => {
  for (const mismatch of [{ type: 'draft_plan' }, { id: 'other' }]) {
    expect(projectChatArtifact({
      status: 'ready', ref: { ...query, state: 'ready' }, value: { ...query, ...mismatch, content: {}, generating: false },
    }, true)).toMatchObject({ status: 'error', retryable: false });
  }
});

test('unrelated messages keep the reader and a change of write access invalidates it', () => {
  const selection = {
    status: 'ready', ref: { ...query, state: 'ready' }, value: { ...query, content: { records: [] }, generating: false },
  } as const;
  const project = (write: boolean) => {
    const result = projectChatArtifact(selection, write);
    if (result?.status !== 'ready') throw Error('Missing projection');
    return result.body;
  };
  const initial = project(false);
  expect(project(false)).toBe(initial);
  expect(project(true)).not.toBe(initial);
});

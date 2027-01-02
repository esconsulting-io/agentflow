import { expect, test } from 'vitest';
import { projectChatArtifact } from '../src/lib/live-chat-workspace-view.js';

const query = { id: 'result', type: 'warehouse_query_result', title: 'Orders' };
function project(content: unknown) {
  return projectChatArtifact({
    ref: { ...query, state: 'ready' }, status: 'ready', value: { ...query, content, generating: false },
  });
}

test('saved warehouse results use the query reader in field order, preserving typed values and limits', () => {
  expect(project({
    fields: ['total', 'active', 'details'],
    columns: [{name:'details',type_family:'variant'}, {name:'total',type_family:'numeric',scale:2}, {name:'active',type_family:'boolean'}],
    records: [{active:false, details:{items:2}, total:0}, {total:null,active:true,details:null}],
    sql_executed: 'SELECT * FROM orders LIMIT 2', truncated: true, effective_limit: 2,
  })).toMatchObject({body:{kind:'warehouse_query_result',value:{
    columns:[{id:'total',kind:'numeric',scale:2},{id:'active',kind:'boolean'},{id:'details',kind:'json'}],
    rows:[{cells:[0,false,{kind:'json',text:'{"items":2}'}]},{cells:[null,true,null]}],
    sql:'SELECT * FROM orders LIMIT 2', truncated:true, limit:2,
  }}});
});

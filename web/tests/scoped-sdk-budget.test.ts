import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import { AgentFlowError } from "../src/lib/responses/errors.ts";
import type { ScopePath } from "../src/lib/responses/resources/admin_scopes.ts";
import {getBudgetApiV1AdminBudgetGet} from '@es-agentflow/sdk';
import {scopedCoreSession} from '../src/lib/scoped-core-session.ts';

for (const [provider,types] of [['standalone',['product','division','team']],['fabrikam',['product','hq_pool','account']]] as const) {
 test(`scoped budget HTTP headers identify one ${provider} owner when the root session already carries scope headers`,async()=>{
  const refs=types.map((scope_type,index)=>({provider,scope_type,scope_id:`synthetic-${index}`}));
  const path:ScopePath={provider_id:provider,path:refs,segments:[],scope:refs.at(-1)!,resolved:true};
  let calls=0;
  const fetcher:typeof fetch=async(_input,init)=>{
   calls++;
   const headers=new Headers(init?.headers);
   assert.equal(headers.get('X-AgentFlow-Scope-Provider'),provider);
   assert.equal(headers.get('X-AgentFlow-Scope-Type'),path.scope.scope_type);
   assert.equal(headers.get('X-AgentFlow-Scope-Id'),path.scope.scope_id);
   assert.deepEqual(JSON.parse(headers.get('X-AgentFlow-Scope-Path')??'null'),refs.map(ref=>({provider,scopeType:ref.scope_type,scopeId:ref.scope_id})));
   assert.equal(headers.get('x-agentflow-tenant'),'synthetic-tenant');
   return Response.json({detail:'Synthetic unavailable authority; no network contacted.'},{status:503});
  };
  const root=fixtureSession({endpoint:'https://synthetic.invalid',strategy:{headers:async()=>({Authorization:'Bearer synthetic-fixture'}),refresh:async()=>{}},
   extra_headers:{'x-agentflow-scope-provider':'old-provider','X-AgentFlow-Scope-Id':'old-id','x-agentflow-tenant':'synthetic-tenant'}
  });
  const request=scopedCoreSession(root,path,fetcher)(new AbortController().signal);
  await assert.rejects(()=>getBudgetApiV1AdminBudgetGet(request()), (e:unknown)=>e instanceof AgentFlowError && e.status_code===503);
  assert.equal(calls,1);
  assert.equal(root.transport.extra_headers['x-agentflow-scope-provider'],'old-provider');
 });
}

import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createSdkWikiRepository} from '../src/lib/sdk-wiki-repository.ts';
import {createWikiEditor,WikiSessionChangedError} from '../src/lib/wiki.ts';
import {sdkApiFixture} from './fixtures/sdk-agents-api.ts';

// Core alpha framework/execution/runtime_partition.py: PERSONAL_SCOPE_REQUIRED_DETAIL.
const required='A verified selected scope is required for personal Wiki and Memory.';
for(const [status,detail,scopeRequired] of [[403,required,true],[403,'Permission denied',false],[401,required,false]] as const){
 test(`Wiki ${status} ${scopeRequired?'selected-scope requirement':'other denial'} preserves the correct reason while fencing private edits`,async()=>{
  const calls:string[]=[];
  const fetcher:typeof fetch=async(input,init)=>{const path=new URL(String(input)).pathname;calls.push((init?.method??'GET')+' '+path);return path.endsWith('/settings')?Response.json({settings:{},user_id:'fictitious-user',tenant_name:'fictitious-tenant'}):Response.json({detail},{status});};
  const client=fixtureSession({endpoint:'https://wiki-scope.invalid/api/agentflow',extra_headers:{'x-agentflow-tenant':'fictitious-tenant'},strategy:{headers:async()=>({Authorization:'Bearer fictitious-wiki-scope'}),refresh:async()=>{throw Error('Unexpected credential refresh');}}});
  const repository=createSdkWikiRepository({client,session:client,context:{provider:sdkApiFixture().scopeProviders[0]!,path:null},fetch:fetcher});
  await assert.rejects(repository.list('',null,new AbortController().signal),error=>error instanceof WikiSessionChangedError&&error.message===(scopeRequired?'Use Switch product and scope to select a product or scope for your personal Wiki.':'The original Wiki session ended. Reopen the workspace.'));
  const editor=createWikiEditor(repository,()=>{});await editor.open('private/notes.md');assert.equal(editor.state.phase,'retired');assert.equal(editor.state.message,scopeRequired?'Use Switch product and scope to select a product or scope for your personal Wiki.':'The original Wiki session ended. Reopen the workspace.');assert.equal(editor.state.baseline,null);assert.deepEqual(editor.state.draft,{path:'',content:''});editor.create();await editor.save();assert.deepEqual(calls,['GET /api/agentflow/api/v1/settings','GET /api/agentflow/api/v1/wiki/tree']);repository.retire();
 });
}

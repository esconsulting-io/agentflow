import assert from 'node:assert/strict';
import test from 'node:test';
import {readToolsPolicy,toolsScopeTarget} from '../src/lib/tools-scope.ts';
import {defaultDemoContext} from '../src/lib/demo-scope-directory.ts';
import {createDemoToolsRepository} from '../src/lib/demo-tools-repository.ts';
import {beginToolWrite,pendingToolWrite,verifyToolWrite} from '../src/lib/tools-operation-outcomes.ts';
import type {ToolsHost} from '../src/lib/tools-workspace.ts';
import type {ToolSettings} from '../src/lib/tool-settings.ts';
const host:ToolsHost={state:'ready',permissions:{manage:true,approval:true,execute:true},mainAgentId:'main',identity:{tenantKey:'scope-unit-tenant',principalId:'scope-unit-user'}};
test('effective policy rejects stale paths and foreign owners while omitting unrelated configuration',()=>{
 const target=toolsScopeTarget(defaultDemoContext)!,owner=target.path[0]!,decision={version:'v1',registered:false,strategy:null,resource_type:'tool',resource_id:'tool',binding_action:'add',enabled:true,binding_document:{enabled:true,unexpected_credential:'synthetic-only'},source_type:'inherited',provider:owner.provider,scope_type:owner.scope_type,scope_id:owner.scope_id,binding_id:null};
 const value={provider_id:target.provider_id,path:target.path,config:{unexpected_credential:'synthetic-only'},sources:[],resource_bindings:[],resource_decisions:[decision],tool_decisions:[]};
 const result=readToolsPolicy(value,target);assert.deepEqual(result.config,{});assert.deepEqual(result.resource_decisions[0]!.binding_document,{enabled:true});
 assert.throws(()=>readToolsPolicy({...value,path:target.path.slice(1)},target),/does not match/);
 assert.throws(()=>readToolsPolicy({...value,resource_decisions:[{...decision,scope_id:'foreign-owner'}]},target),/ownership/);
 assert.throws(()=>readToolsPolicy({...value,resource_decisions:[decision,decision]},target),/ownership/);
});
test('demo tenant resources survive leaf changes while another tenant stays isolated from authorized principals',async()=>{
 const repository=createDemoToolsRepository(),signal=new AbortController().signal,first={key:'leaf-A',host},second={key:'leaf-B',host};
 const created=await repository.createIntegration(first,{slug:'global_api',display_name:'Global API',description:'Global resource',base_url:'https://api.example.invalid',auth_type:'none'},signal);
 assert.equal((await repository.retrieveIntegration(second,created.id,signal)).id,created.id);
 await assert.rejects(()=>repository.createIntegration(second,{slug:'global_api',display_name:'Global API',description:'Global resource',base_url:'https://api.example.invalid',auth_type:'none'},signal),/unique/);
 assert.equal((await repository.retrieveIntegration({key:'leaf-C',host:{...host,identity:{tenantKey:'scope-unit-tenant',principalId:'other-authorized-admin'}}},created.id,signal)).id,created.id);
 await assert.rejects(()=>repository.retrieveIntegration({key:'leaf-B',host:{...host,identity:{tenantKey:'other-tenant',principalId:'scope-unit-user'}}},created.id,signal),/unavailable/);
});
test('unknown metadata requires the saved values and a later revision, including after a leaf change',()=>{
 const first={key:'A',host},second={key:'B',host},record:ToolSettings={id:'unknown-tool',name:'lookup',source:'custom',agentId:'main',revision:8,description:'Original',group:null,tags:[],enabled:true,requiresApproval:false};
 beginToolWrite(first,{id:record.id,stage:'metadata',expected:{description:'Saved'},minimumRevision:9});
 assert.ok(pendingToolWrite(second,record.id));assert.equal(verifyToolWrite(second,{...record,description:'Saved'}),false);assert.equal(verifyToolWrite(second,{...record,revision:9}),false);assert.equal(verifyToolWrite(second,{...record,revision:9,description:'Saved'}),true);assert.equal(pendingToolWrite(first,record.id),undefined);
});

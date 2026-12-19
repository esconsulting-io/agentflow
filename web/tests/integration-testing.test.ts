import assert from 'node:assert/strict';
import test from 'node:test';
import {readIntegrationTest} from '../src/lib/integration-testing.ts';
import {createDemoToolsRepository} from '../src/lib/demo-tools-repository.ts';
test('integration test normalization rejects ambiguous responses and retains only a public outcome',()=>{
 for(const input of [null,{},[],{ok:'true'},{ok:1}])assert.throws(()=>readIntegrationTest(input),/could not be verified/);
 assert.deepEqual(readIntegrationTest({ok:false,error:'fixture-only-sensitive-upstream',token:'fixture-only-token'}),{ok:false,error:'Connection failed.'});
 assert.deepEqual(readIntegrationTest({ok:true,error:'fixture-only-sensitive-upstream'}),{ok:true,error:null});
});
test('saved integration tests send only the captured ID and enforce the method and admin boundary',async t=>{
 const calls:{url:string;body:unknown}[]=[];t.mock.method(globalThis,'fetch',async(url:string,init:RequestInit)=>{calls.push({url:String(url),body:JSON.parse(String(init.body))});return new Response(JSON.stringify({ok:true,error:null,api_key:'fixture-only-secret'}));});
 const repository=createDemoToolsRepository(),host={state:'ready',mainAgentId:'main',permissions:{manage:true,approval:true,execute:true},operationsUrl:'/demo/tools/manage.json'} as const,signal=new AbortController().signal;
 assert.deepEqual(await repository.testIntegration({key:'original-owner',host},'saved-api',signal),{ok:true,error:null});assert.equal(new URL(calls[0].url,'https://preview.invalid').searchParams.get('context'),'original-owner');assert.deepEqual(calls[0].body,{operation:'test-integration',integration_id:'saved-api'});
 await assert.rejects(repository.testIntegration({key:'other-owner',host:{...host,permissions:{...host.permissions,manage:false}}},'saved-api',signal),(error:any)=>error.status===403);
 await assert.rejects(repository.testIntegration({key:'other-owner',host:{...host,operationsUrl:undefined}},'saved-api',signal),(error:any)=>error.status===501);assert.equal(calls.length,1);
});

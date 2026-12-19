import test from 'node:test';
import assert from 'node:assert/strict';
import {ref,shallowRef} from 'vue';
import {createModelAccessProbes,modelProbeCredentials} from '../src/lib/model-access-probes.ts';
import type {ModelProviderDraft} from '../src/lib/model-access-provider-draft.ts';
import type {ModelAccessRepository} from '../src/lib/model-access-repository.ts';
import {modelAccessApi} from './fixtures/model-access-api.ts';

function draft():ModelProviderDraft{return{provider:'openai',name:'OpenAI',saved:null,allowed:['openai/chat-a'],authMode:'api_key',region:'',apiKey:'fixture-only-first',accessKeyId:'',secretAccessKey:'',sessionToken:'',query:'',revision:0};}
function deferred<T>(){let resolve!:(value:T)=>void;const promise=new Promise<T>(r=>resolve=r);return{promise,resolve};}
test('a service completion that ignores cancellation cannot certify a newer credential draft',async()=>{
 const api=modelAccessApi(),value=shallowRef(draft()),context=ref('tenant-a/client-a'),pending=deferred<{valid:boolean;error:null;tested_models:string[]}>();let signal:AbortSignal|undefined;
 const repository:ModelAccessRepository={mode:'demo',async host(){return api.host as Awaited<ReturnType<ModelAccessRepository['host']>>;},async readConfigurations(){return api.inspect();},async readModelOptions(){return structuredClone(api.catalog);},async testCredentials(_body,current){signal=current;return pending.promise;}};
 const owner=createModelAccessProbes({draft:()=>value.value,models:()=>api.catalog.agentflow_catalog_models.filter(m=>m.provider==='openai'),repository:()=>repository,contextKey:()=>context.value,catalogRevision:()=>0,canManage:()=>true,canTest:()=>true,canDiscover:()=>true,acceptCatalog(){assert.fail('Test must not change the catalog.');}});
 const action=owner.test();assert.equal(owner.view.value.busy,true);
 value.value={...value.value,apiKey:'fixture-only-second',revision:1};assert.equal(signal?.aborted,true);assert.equal(owner.view.value.busy,false);
 pending.resolve({valid:true,error:null,tested_models:['openai/chat-a']});await action;assert.equal(owner.view.value.status,null);assert.deepEqual(owner.view.value.tested,[]);assert.equal(value.value.apiKey,'fixture-only-second');owner.dispose();
});
test('a catalog response from the former tenant cannot replace the current provider catalog',async()=>{
 const api=modelAccessApi(),d={...draft(),provider:'bedrock',region:'us-east-1'},context=ref('tenant-a/client-a'),pending=deferred<typeof api.catalog>();let accepted=0;
 const repository:ModelAccessRepository={mode:'demo',async host(){return api.host as Awaited<ReturnType<ModelAccessRepository['host']>>;},async readConfigurations(){return api.inspect();},async readModelOptions(){return structuredClone(api.catalog);},async discoverModels(){return pending.promise;}};
 const owner=createModelAccessProbes({draft:()=>d,models:()=>[],repository:()=>repository,contextKey:()=>context.value,catalogRevision:()=>0,canManage:()=>true,canTest:()=>true,canDiscover:()=>true,acceptCatalog(){accepted++;}});
 const action=owner.refresh();assert.equal(owner.view.value.busy,true);context.value='tenant-b/client-b';pending.resolve(structuredClone(api.catalog));await action;assert.equal(accepted,0);assert.equal(owner.view.value.status,null);owner.dispose();
});
test('probe payloads trim ordinary keys and reject incomplete or boundary-whitespace Bedrock replacements',()=>{
 assert.equal(modelProbeCredentials({...draft(),apiKey:' fixture-only-key '})?.api_key,'fixture-only-key');
 const aws={...draft(),provider:'bedrock',authMode:'aws_credentials' as const,region:'us-east-1',apiKey:'',accessKeyId:'fixture-only-access',secretAccessKey:'fixture-only-secret'};
 assert.equal(modelProbeCredentials({...aws,secretAccessKey:''}),null);assert.equal(modelProbeCredentials({...aws,sessionToken:' fixture-only-token'}),null);assert.equal(modelProbeCredentials({...aws,region:'us-east-1 '}),null);assert.equal(modelProbeCredentials({...aws,accessKeyId:' fixture-only-access'}),null);
 const valid=modelProbeCredentials(aws);assert.equal(valid?.aws_region,'us-east-1');assert.equal(Object.hasOwn(valid!,'aws_session_token'),false);assert.equal(Object.hasOwn(valid!,'api_key'),false);
});

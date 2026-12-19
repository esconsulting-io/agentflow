import assert from 'node:assert/strict';
import {test} from 'node:test';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createSdkKnowledgeBasesRepository} from '../src/lib/sdk-knowledge-bases-repository.ts';
import {createKnowledgeBaseSearch,defaultKnowledgeBaseSearchOptions,knowledgeBaseSearchCustom,knowledgeBaseSearchGroups,knowledgeBaseSearchNumber,knowledgeBaseSearchRequest,knowledgeBaseSearchScore} from '../src/lib/knowledge-base-search.ts';
import {authorizedPath,sdkApiFixture} from './fixtures/sdk-agents-api.ts';
const id='90000000-0000-4000-8000-000000000119',other='90000000-0000-4000-8000-000000000118';
function setup(){const api=sdkApiFixture();api.knowledgeBaseSearchResults.set(id,[{id:'result-one',title:'Saved title',source_file:'Saved.md',source:'Unmapped raw source',content:'Saved retrieval',score:.031}]);api.knowledgeBaseSearchResults.set(other,[{id:'result-other',content:'Current target retrieval',score:4,score_kind:'bm25'}]);const client=fixtureSession({endpoint:'https://sdk.example.invalid',strategy:{headers:async()=>({Authorization:'Bearer synthetic-sdk-test'})} });return{api,repository:createSdkKnowledgeBasesRepository({client,providerId:'standalone',scope:authorizedPath,fetch:api.fetcher})};}
test('retrieval options distinguish blank, invalid and zero values without forwarding an unsupported UI flag',()=>{
 assert.equal(knowledgeBaseSearchNumber('',.7),undefined);assert.equal(knowledgeBaseSearchNumber('NaN',.7),.7);assert.equal(knowledgeBaseSearchNumber('Infinity',.7),.7);assert.equal(knowledgeBaseSearchNumber('',.7,true),.7);assert.equal(knowledgeBaseSearchNumber('0',.7),0);
 const defaults=defaultKnowledgeBaseSearchOptions();assert.equal(knowledgeBaseSearchCustom({...defaults,topK:20,threshold:.9,searchType:'keyword'}),false);assert.equal(knowledgeBaseSearchCustom({...defaults,neighbors:undefined}),true);
 const request=knowledgeBaseSearchRequest(' Raw query ',{...defaults,topK:undefined,alpha:0,threshold:0,fieldWeighting:true});assert.equal(request.query,' Raw query ');assert.equal(request.alpha,0);assert.equal(request.similarity_threshold,0);assert.equal(request.limit,undefined);assert.equal('field_alphas'in request,false);assert.equal('fieldWeighting'in request,false);
});
test('real SDK retrieval snapshots original parameters and authorizes the selected scope',async()=>{
 const {api,repository}=setup(),state=createKnowledgeBaseSearch(),options=defaultKnowledgeBaseSearchOptions();state.query.value='Original query';await state.run(repository,id,options);const call=api.calls.find(call=>call.method==='POST')!;assert.equal(call.path,`/api/v1/knowledge-bases/${id}/search`);assert.equal(call.headers.get('x-agentflow-scope-id'),authorizedPath.scope.scope_id);assert.match(call.headers.get('authorization')!,/^Bearer /);options.alpha=.8;state.visibleOptions(options);state.query.value='Edited query';assert.equal(state.submitted.value!.payload.alpha,.5);assert.equal(state.changed.value,true);api.knowledgeBaseSearchResults.get(id)![0]!.content='Later external data';assert.equal(state.response.value!.documents[0]!.content,'Saved retrieval');
});
test('rejected and incomplete retrieval preserve independently saved prior results instead of claiming no matches',async()=>{
 const {api,repository}=setup(),state=createKnowledgeBaseSearch(),options=defaultKnowledgeBaseSearchOptions();state.query.value='First query';await state.run(repository,id,options);state.query.value='Current query';api.failures.set(`POST /api/v1/knowledge-bases/${id}/search`,403);await state.run(repository,id,options);assert.equal(state.phase.value,'error');assert.equal(state.submitted.value!.payload.query,'First query');assert.equal(state.previous.value,true);assert.equal(state.response.value!.documents.length,1);api.failures.clear();api.knowledgeBaseSearchResults.set(id,[]);api.knowledgeBaseSearchMetadata.set(id,{errors:[{kb_id:id,kb_name:'Original KB',error:'index_processing',message:'Index is processing.'}]});await state.run(repository,id,options);assert.equal(state.phase.value,'incomplete');assert.match(state.error.value!,/Index is processing/);assert.equal(state.response.value!.documents.length,1);assert.equal(state.previous.value,true);
});
test('a late retrieval after reset cannot replace the next selected target and score kinds remain distinct',async()=>{
 const {api,repository}=setup(),state=createKnowledgeBaseSearch(),options=defaultKnowledgeBaseSearchOptions();let release!:()=>void,entered!:()=>void;const hold=new Promise<void>(resolve=>release=resolve),started=new Promise<void>(resolve=>entered=resolve);api.setBeforeRequest(async call=>{if(call.path===`/api/v1/knowledge-bases/${id}/search`){entered();await hold;}});state.query.value='Old target';const old=state.run(repository,id,options);await started;state.reset();state.query.value='New target';await state.run(repository,other,options);release();await old;assert.equal(state.phase.value,'ready');assert.equal(state.response.value!.documents[0]!.content,'Current target retrieval');const row=knowledgeBaseSearchGroups(state.response.value!)[0]!.rows[0]!;assert.equal(row.score,'BM25 4');assert.equal(knowledgeBaseSearchScore(.031,'rrf'),'RRF 0.031');assert.equal(knowledgeBaseSearchScore(.875,'cosine_similarity'),'Cosine similarity 0.875');assert.equal(knowledgeBaseSearchScore(.556,null),'56%');assert.equal(knowledgeBaseSearchScore(null,'bm25'),'n/a');
});

test('retry uses the failed search query and options even after editing the form', async () => {
 const { api, repository } = setup();
 const state = createKnowledgeBaseSearch();
 const options = { ...defaultKnowledgeBaseSearchOptions(), topK: 12 };
 const key = `POST /api/v1/knowledge-bases/${id}/search`;
 api.failures.set(key, 503);
 state.query.value = 'Original incident';
 await state.run(repository, id, options);
 assert.equal(state.phase.value, 'error');
 state.query.value = 'Different incident';
 state.visibleOptions({ ...options, topK: 3 });
 api.failures.delete(key);
 await state.retry(repository, id);
 assert.equal(state.phase.value, 'ready');
 assert.equal(state.submitted.value?.payload.query, 'Original incident');
 assert.equal(state.submitted.value?.payload.limit, 12);
 assert.equal(state.changed.value, true);
});

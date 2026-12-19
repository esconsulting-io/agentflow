import assert from 'node:assert/strict';
import {test} from 'node:test';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createSdkKnowledgeBasesRepository} from '../src/lib/sdk-knowledge-bases-repository.ts';
import {createKnowledgeBaseFileOperations,knowledgeBaseFileRows,visibleKnowledgeBaseFiles} from '../src/lib/knowledge-base-files.ts';
import {authorizedPath,sdkApiFixture} from './fixtures/sdk-agents-api.ts';
const id='90000000-0000-4000-8000-000000000088',signal=()=>new AbortController().signal;
function setup(loseUpload=false,afterRead?:(api:ReturnType<typeof sdkApiFixture>,url:URL)=>void){const api=sdkApiFixture();api.knowledgeBases.push({id,name:'Saved files KB',file_count:0,chunk_count:0,processing_status:'ready',requires_refresh:false});const fetcher:typeof fetch=async(input,init)=>{const response=await api.fetcher(input,init);if((init?.method??'GET')==='GET')afterRead?.(api,new URL(typeof input==='string'?input:input instanceof URL?input.href:input.url));if(loseUpload&&init?.method==='POST')throw new TypeError('Response lost');return response;};const client=fixtureSession({endpoint:'https://sdk.example.invalid',strategy:{headers:async()=>({Authorization:'Bearer synthetic-sdk-test'})} });return{api,repository:createSdkKnowledgeBasesRepository({client,providerId:'standalone',scope:authorizedPath,fetch:fetcher})};}
test('replacement between metadata and source reads cannot change an observed file deletion target',async()=>{
 const original='90000000-0000-4000-8000-000000000001',replacement='90000000-0000-4000-8000-000000000002';
 for(const next of [{filename:'Replacement.txt',size_bytes:19},{filename:'Original.txt',size_bytes:8}]){
  let replaced=false;
  const {api,repository}=setup(false,(api,url)=>{if(!replaced&&url.pathname===`/api/v1/knowledge-bases/${id}/files`){replaced=true;api.knowledgeBaseFiles.set(id,[{...next,document_id:'document-original',source_generation:replacement}]);}});
  api.knowledgeBaseFiles.set(id,[{filename:'Original.txt',document_id:'document-original',source_generation:original,size_bytes:8}]);
  const record=await repository.retrieve(id,signal()),files=await repository.files(id,signal()),row=knowledgeBaseFileRows(files,record)[0]!,store=createKnowledgeBaseFileOperations();
  assert.equal(replaced,true);await store.run('original','Product',repository,record,files,{kind:'delete',file:row});
  assert.equal(api.knowledgeBaseFiles.get(id)?.some(file=>file.source_generation===replacement),true,'a stale row must preserve the inter-read replacement, including the same name and size');
  assert.equal(row.name,'Original.txt');assert.equal(row.source.size_bytes,8);assert.equal(row.generation,original);assert.equal(store.entries.value[0]!.phase,'rejected');
  assert.equal(new URLSearchParams(api.calls.find(call=>call.method==='DELETE')!.search).get('generation'),original);
 }
});
test('legacy files without a version display metadata and generation from one authoritative source record',async()=>{
 const replacement='90000000-0000-4000-8000-000000000002';let replaced=false;
 const {api,repository}=setup(false,(api,url)=>{if(!replaced&&url.pathname===`/api/v1/knowledge-bases/${id}/files`){replaced=true;api.knowledgeBaseFiles.set(id,[{filename:'Replacement.pdf',document_id:'document-original',source_generation:replacement,size_bytes:19,media_type:'application/pdf',processing_status:'processing',chunk_count:7}]);}});
 api.knowledgeBaseFiles.set(id,[{filename:'Original.txt',display_name:'Stale title',filepath:'private/old.txt',file_type:'.txt',document_id:'document-original',size_bytes:8,last_modified:'2020-01-01T00:00:00Z'}]);
 const record=await repository.retrieve(id,signal()),files=await repository.files(id,signal()),row=knowledgeBaseFileRows(files,record)[0]!;
 assert.equal(replaced,true);assert.equal(row.name,'Replacement.pdf');assert.equal(row.generation,replacement);assert.equal(row.source.size_bytes,19);assert.equal(row.contentType,'application/pdf');assert.equal(row.type,'pdf');assert.equal(row.source.chunk_count,7);assert.equal(row.source.processing_status,'processing');assert.equal(row.source.last_modified,'2026-11-13T00:00:00Z');assert.equal(row.path,'');
 const store=createKnowledgeBaseFileOperations();await store.run('original','Product',repository,record,files,{kind:'delete',file:row});assert.equal(store.entries.value[0]!.confirmed,true);assert.equal(new URLSearchParams(api.calls.find(call=>call.method==='DELETE')!.search).get('generation'),replacement);
});
test('files without any observed source generation remain browsable and cannot be deleted',async()=>{
 const {api,repository}=setup();api.knowledgeBaseFiles.set(id,[{filename:'Original.txt',document_id:'document-original',source_generation:null,size_bytes:8}]);
 const record=await repository.retrieve(id,signal()),files=await repository.files(id,signal()),row=knowledgeBaseFileRows(files,record)[0]!;
 assert.equal(row.name,'Original.txt');assert.equal(row.generation,null);const store=createKnowledgeBaseFileOperations();await store.run('original','Product',repository,record,files,{kind:'delete',file:row});assert.equal(api.calls.some(call=>call.method==='DELETE'),false);assert.equal(store.entries.value.length,0);
});
test('file removal retains the displayed generation and rejects a replacement without deleting it',async()=>{
 const {api,repository}=setup(),original='90000000-0000-4000-8000-000000000001',replacement='90000000-0000-4000-8000-000000000002';
 api.knowledgeBaseFiles.set(id,[{filename:'Original.txt',document_id:'document-original',source_generation:original}]);
 const record=await repository.retrieve(id,signal()),files=await repository.files(id,signal()),row=knowledgeBaseFileRows(files,record)[0]!,store=createKnowledgeBaseFileOperations();
 api.knowledgeBaseFiles.get(id)![0]!.source_generation=replacement;
 await store.run('original','Product',repository,record,files,{kind:'delete',file:row});
 assert.equal(store.entries.value[0]!.phase,'rejected');assert.equal(api.knowledgeBaseFiles.get(id)!.length,1);
 const rejected=api.calls.find(call=>call.method==='DELETE')!;
 assert.equal(rejected.path,`/api/v1/knowledge-bases/${id}/sources/document-original`);assert.equal(new URLSearchParams(rejected.search).get('generation'),original);
 const fresh=await repository.files(id,signal());
 await store.run('original','Product',repository,record,fresh,{kind:'delete',file:knowledgeBaseFileRows(fresh,record)[0]!});
 assert.equal(store.entries.value[0]!.confirmed,true);assert.equal(api.knowledgeBaseFiles.get(id)!.length,0);
 assert.equal(new URLSearchParams(api.calls.filter(call=>call.method==='DELETE')[1]!.search).get('generation'),replacement);
});
test('unreadable source versions preserve file browsing and prevent any removal request',async()=>{
 const {api,repository}=setup();api.knowledgeBaseFiles.set(id,[{filename:'Original.txt',document_id:'document-original'}]);
 api.failures.set(`GET /api/v1/knowledge-bases/${id}/sources`,503);
 const record=await repository.retrieve(id,signal()),files=await repository.files(id,signal()),row=knowledgeBaseFileRows(files,record)[0]!;
 assert.equal(row.name,'Original.txt');assert.equal(row.generation,null);
 await createKnowledgeBaseFileOperations().run('original','Product',repository,record,files,{kind:'delete',file:row});
 assert.equal(api.calls.some(call=>call.method==='DELETE'),false);assert.equal(api.knowledgeBaseFiles.get(id)!.length,1);
});
test('mapped files retain unique occurrence identities, source name/type precedence and the host search boundary',async()=>{
 const {api,repository}=setup();api.knowledgeBaseFiles.set(id,[{filename:'Original.txt',display_name:'Display title',filepath:'private/path.txt',document_id:'33333333-3333-4333-8333-333333333333',source_generation:null,media_type:'text/plain',file_type:'.TXT',processing_status:'processing'},{filename:'Original.txt',filepath:'private/path.txt',document_id:'33333333-3333-4333-8333-333333333333',source_generation:null,media_type:'text/markdown',created_at:'2026-01-01T00:00:00Z'}]);const record=await repository.retrieve(id,signal()),rows=knowledgeBaseFileRows(await repository.files(id,signal()),record);assert.notEqual(rows[0]!.id,rows[1]!.id);assert.equal(rows[0]!.name,'Display title');assert.equal(rows[0]!.type,'txt');assert.equal(rows[1]!.type,'text/markdown');assert.equal(visibleKnowledgeBaseFiles(rows,'saved files',null).length,2);assert.equal(visibleKnowledgeBaseFiles(rows,'private/path',null).length,0);assert.equal(visibleKnowledgeBaseFiles(rows,'processing',null).length,0);
});
test('duplicate-name uploads require distinct ready document identities before confirmation',async()=>{
 const {api,repository}=setup(),record=await repository.retrieve(id,signal()),store=createKnowledgeBaseFileOperations();await store.run('original','Product',repository,record,[],{kind:'upload',files:[new File(['one'],'same.txt'),new File(['two'],'same.txt')]});let entry=store.entries.value[0]!;assert.equal(entry.phase,'accepted');assert.equal(entry.confirmed,false);assert.equal(entry.job?.files_queued,2);const saved=api.knowledgeBaseFiles.get(id)!;saved[0]!.processing_status='completed';saved[1]!.processing_status='completed';const secondId=saved[1]!.document_id;saved[1]!.document_id=saved[0]!.document_id;await store.reconcile(entry.key);assert.equal(store.entries.value[0]!.confirmed,false,'duplicated server row is not two confirmed documents');saved[1]!.document_id=secondId;await store.reconcile(entry.key);entry=store.entries.value[0]!;assert.equal(entry.confirmed,true);const write=api.calls.find(c=>c.method==='POST')!;assert.equal(write.headers.get('x-agentflow-scope-id'),authorizedPath.scope.scope_id);assert.deepEqual(await Promise.all((write.body.files as File[]).map(file=>file.text())),['one','two']);
});
test('lost upload response retains real Files and original target without inferring request identity from matching names',async()=>{
 const {api,repository}=setup(true),record=await repository.retrieve(id,signal()),store=createKnowledgeBaseFileOperations(),file=new File(['source'],'guide.txt');await store.run('original','Product',repository,record,[],{kind:'upload',files:[file]});const entry=store.entries.value[0]!;assert.equal(entry.phase,'uncertain');assert.equal(entry.files[0],file);assert.equal(api.knowledgeBaseFiles.get(id)?.length,1);api.knowledgeBaseFiles.get(id)![0]!.processing_status='completed';await store.reconcile(entry.key);assert.equal(store.entries.value[0]!.phase,'uncertain');assert.equal(store.entries.value[0]!.confirmed,false);assert.match(store.entries.value[0]!.error!,/cannot safely identify/);assert.equal(api.calls.filter(c=>c.method==='POST').length,1);
});

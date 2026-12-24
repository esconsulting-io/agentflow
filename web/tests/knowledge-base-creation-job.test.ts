import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createSdkKnowledgeBasesRepository} from '../src/lib/sdk-knowledge-bases-repository.ts';
import {kbIndexWire} from './fixtures/kb-index-recovery.ts';

test('creation polling stays bound to its original receipt, knowledge base and job operation',async()=>{
 const fixture=kbIndexWire(),batch=structuredClone(fixture.batch),signal=new AbortController().signal;
 const fetcher:typeof fetch=async(input,init)=>{
  const path=new URL(String(input)).pathname;
  if(init?.method==='POST'&&path.endsWith('/from-url'))return Response.json({knowledge_base_id:fixture.before.id,job_id:batch.id});
  if(path.endsWith('/batches/'+batch.id))return Response.json(batch);
  return Response.json({detail:'Unexpected test route'},{status:404});
 };
 const client=fixtureSession({endpoint:'https://fixture.invalid',strategy: { headers: async () => ({ Authorization: "Bearer synthetic" }) } });
 const repository=createSdkKnowledgeBasesRepository({client,providerId:'standalone',scope:null,fetch:fetcher});
 const result=await repository.create!({source:'website',options:{visibility:'private',name:'Fictitious base',website_url:'https://source.invalid'}},null,signal);
 assert.equal(result.operation?.id,batch.id);
 assert.equal((await repository.operation!(batch.id,signal)).knowledge_base_id,fixture.before.id);
 batch.metadata.config.kb_id='another-base';
 await assert.rejects(repository.operation!(batch.id,signal),/identity/);
 batch.metadata.config.kb_id=fixture.before.id;batch.metadata.operation='unrelated-job';
 await assert.rejects(repository.operation!(batch.id,signal),/identity/);
 await assert.rejects(repository.operation!('unknown-receipt',signal),/receipt/);
});

import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import { type ScopePath } from "../src/lib/responses/resources/admin_scopes.ts";
import {createSdkKnowledgeBasesRepository} from '../src/lib/sdk-knowledge-bases-repository.ts';
import {kbCatalogWire} from './fixtures/knowledge-base-catalog.ts';
test('KB overview keeps actual Core file and chunk counts when its processing statistics have no count fields',async()=>{
 const raw=kbCatalogWire(),scope:ScopePath={provider_id:'standalone',scope:{...raw.owner_scope},path:[{...raw.owner_scope}],resolved:true,segments:[]};const fetcher:typeof fetch=async()=>Response.json(raw),client=fixtureSession({endpoint:'https://catalog-counts.invalid',strategy:{headers:async()=>({Authorization:'Bearer fictitious-catalog-counts'}),refresh:async()=>{throw Error('Unexpected refresh');}} });const repository=createSdkKnowledgeBasesRepository({client,providerId:'standalone',scope,fetch:fetcher}),saved=await repository.retrieve(raw.id,new AbortController().signal);assert.equal(saved.processingStats?.totalFiles,2);assert.equal(saved.processingStats?.totalChunks,9);assert.equal(saved.processingStats?.averageChunkSize,133.3);
});

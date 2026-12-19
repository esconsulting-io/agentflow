import test from 'node:test';
import assert from 'node:assert/strict';
import {verifyKbReplacement} from '../src/lib/kb-replacement.ts';
import {kbReplacementWire} from './fixtures/kb-replacement.ts';
function fixture(){const f=kbReplacementWire();return{f,expected:{kbId:f.inventory.kb_id,jobId:f.receipt.job_id,actor:'fictitious-user',tenant:'fictitious-tenant',target:f.replacement,fileName:f.published.sources[0]!.original_filename,sizeBytes:f.published.sources[0]!.size_bytes},check:()=>verifyKbReplacement({kbId:f.inventory.kb_id,jobId:f.receipt.job_id,actor:'fictitious-user',tenant:'fictitious-tenant',target:f.replacement,fileName:f.published.sources[0]!.original_filename,sizeBytes:f.published.sources[0]!.size_bytes},f.batch,f.output,f.published)};}
test('KB replacement verifies exact owned batch output and its published source generation',()=>{
 const {f,check}=fixture();assert.equal(f.output.results[0]!.input.source_version.generation,f.published.sources[0]!.generation);assert.equal(check().phase,'completed');
});
test('KB replacement queued acceptance and failed work cannot become completed from an inventory observation',()=>{
 const {f,check}=fixture();f.batch.status='queued';assert.equal(check().phase,'pending');f.batch.status='failed';assert.equal(check().phase,'failed');f.batch.status='cancelled';assert.equal(check().phase,'cancelled');
});
test('KB replacement refuses another actor, tenant, KB or job even when names and counts match',()=>{
 for(const kind of ['actor','tenant','kb','job']){const {f,check}=fixture();if(kind==='actor')f.batch.created_by_user_id='another-user';if(kind==='tenant')f.batch.metadata.tenant_id='another-tenant';if(kind==='kb')f.batch.metadata.config.kb_id='88888888-8888-4888-8888-888888888888';if(kind==='job')f.output.id='88888888-8888-4888-8888-888888888888';assert.equal(check().phase,'unverified',kind);}
});
test('KB replacement requires the exact checkpoint generation and full source inventory, without filename attribution',()=>{
 for(const kind of ['generation','still-present','partial','failed-item']){const {f,check}=fixture();if(kind==='generation')f.published.sources[0]!.generation='88888888-8888-4888-8888-888888888888';if(kind==='still-present'){f.published.sources.push(f.inventory.sources[0]!);f.published.total_count=2;}if(kind==='partial'){f.published.has_more=true;(f.published as {next_cursor:string|null}).next_cursor='fictitious-next';}if(kind==='failed-item')f.batch.failed_items=1;assert.equal(check().phase,'unverified',kind);}
});
test('KB replacement empty extraction is distinct and verifies that the original remains retained',()=>{
 const {f,check}=fixture();f.batch.empty_items=1;f.batch.indexed_items=0;f.output.results[0]!.result.status='skipped_empty';f.output.results[0]!.result.chunk_count=0;f.published.sources[0]!.state='empty';(f.published.sources[0]! as {published_generation:string|null}).published_generation=null;f.published.sources[0]!.chunk_count=0;f.published.sources.push(f.inventory.sources[0]!);f.published.total_count=2;assert.equal(check().phase,'empty');f.published.sources.pop();f.published.total_count=1;assert.equal(check().phase,'unverified');
});

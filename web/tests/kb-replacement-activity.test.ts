import test from 'node:test';
import assert from 'node:assert/strict';
import {createKbReplacementActivity,kbReplacementNeedsDepartureGuard} from '../src/lib/kb-replacement-activity.ts';
import {KbReplacementWriteError,type KbReplacementRepository,type KbReplacementVerification} from '../src/lib/kb-replacement.ts';
import {parseKbAvailabilitySnapshot} from '../src/lib/kb-availability.ts';
import {kbCatalogWire} from './fixtures/knowledge-base-catalog.ts';
import {kbReplacementWire} from './fixtures/kb-replacement.ts';
import type {KnowledgeBaseSourceResponse,KnowledgeBaseSourcesResponse} from '@es-agentflow/sdk';
function fixture(){
 const wire=kbReplacementWire(),raw=kbCatalogWire(),scope={provider_id:'standalone',scope:{...raw.owner_scope},path:[{...raw.owner_scope}],resolved:true,segments:[]},detail=parseKbAvailabilitySnapshot(raw,'["fictitious-tenant","fictitious-user"]',false,scope),snapshot={detail,binding:'fictitious-binding',inventory:wire.inventory as KnowledgeBaseSourcesResponse,canReplace:true,reason:null},file=new File(['Fictitious replacement bytes'],'Fictitious replacement.txt');
 const state={writes:0,reads:0,lost:false,hold:null as Promise<void>|null,verification:{phase:'pending',message:'Fictitious pending replacement'} as KbReplacementVerification};
 const receipt={owner:detail.owner,binding:snapshot.binding,before:detail,expected:{kbId:detail.id,jobId:wire.receipt.job_id,actor:'fictitious-user',tenant:'fictitious-tenant',target:wire.replacement,fileName:file.name,sizeBytes:file.size},fileName:file.name,sizeBytes:file.size};
 const repository:KbReplacementRepository={key:'fictitious-replacement',detach(){},retire(){},async read(){state.reads++;return structuredClone(snapshot);},async replace(){state.writes++;if(state.hold)await state.hold;if(state.lost)throw new KbReplacementWriteError('uncertain');return{receipt,verification:state.verification,readbackError:null};},async check(){return state.verification;}};
 return{state,snapshot,file,repository,source:wire.inventory.sources[0]! as KnowledgeBaseSourceResponse};
}
test('KB replacement unknown activity retains its original context and reconciles using stable reads without replay',async()=>{
 const f=fixture(),store=createKbReplacementActivity();f.state.lost=true;await store.run('original','Original scope',f.repository,f.snapshot,f.source,f.file);const entry=store.entries.value[0]!;assert.equal(entry.phase,'uncertain');assert.equal(kbReplacementNeedsDepartureGuard(entry),true);assert.equal(Object.values(entry).some(value=>value instanceof File),false);await store.run('original','Original scope',f.repository,f.snapshot,f.source,f.file);assert.equal(f.state.writes,1);await store.check(entry.key,f.repository,'another-context');assert.equal(f.state.reads,0);await store.check(entry.key,f.repository,'original');assert.equal(store.entries.value[0]!.phase,'uncertain');await store.adopt(entry.key,f.repository,'original');assert.equal(store.entries.value[0]!.phase,'resolved');assert.equal(store.blocked('original',f.snapshot.detail.id),false);assert.equal(f.state.writes,1);store.retire();
});
test('KB replacement actor retirement clears private source labels and ignores a late acknowledged result',async()=>{
 const f=fixture(),store=createKbReplacementActivity();let release!:()=>void;f.state.hold=new Promise<void>(r=>release=r);const replacing=store.run('original','Private original scope',f.repository,f.snapshot,f.source,f.file);try{assert.equal(store.entries.value[0]!.phase,'sending');assert.equal(store.observe('["fictitious-tenant","replacement-user"]'),false);assert.deepEqual(store.entries.value,[]);}finally{release();}await replacing;assert.deepEqual(store.entries.value,[]);assert.equal(store.retired.value,true);assert.equal(f.state.writes,1);
});
test('KB replacement a queued owned job remains blocked and departure-guarded until verified completion',async()=>{
 const f=fixture(),store=createKbReplacementActivity();await store.run('original','Original scope',f.repository,f.snapshot,f.source,f.file);const key=store.entries.value[0]!.key;assert.equal(store.blocked('original',f.snapshot.detail.id),true);assert.equal(kbReplacementNeedsDepartureGuard(store.entries.value[0]!),true);f.state.verification={phase:'completed',message:'Fictitious verified replacement'};await store.check(key,f.repository,'original');assert.equal(store.entries.value[0]!.verification?.phase,'completed');assert.equal(store.blocked('original',f.snapshot.detail.id),false);assert.equal(kbReplacementNeedsDepartureGuard(store.entries.value[0]!),false);assert.equal(f.state.writes,1);store.retire();
});
test('KB replacement a failed owned job requires fresh source review before a new explicit action',async()=>{
 const f=fixture(),store=createKbReplacementActivity();f.state.verification={phase:'failed',message:'Fictitious ingestion failed'};await store.run('original','Original scope',f.repository,f.snapshot,f.source,f.file);const key=store.entries.value[0]!.key;assert.equal(store.blocked('original',f.snapshot.detail.id),true);await store.check(key,f.repository,'original');f.snapshot.detail.updatedAt='2026-11-20T04:59:00.123456Z';await store.adopt(key,f.repository,'original');assert.equal(store.entries.value[0]!.phase,'accepted');await store.adopt(key,f.repository,'original');assert.equal(store.entries.value[0]!.phase,'resolved');assert.equal(f.state.writes,1);store.retire();
});

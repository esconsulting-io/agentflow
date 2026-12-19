import type { KnowledgeBaseRefreshJob } from "./responses/knowledge-bases.ts";
import type {KnowledgeBaseSourcesResponse as KnowledgeBaseSourcePage} from '@es-agentflow/sdk';
import {kbAvailabilityRecord as record,sameKbAvailabilityBinding} from './kb-availability.ts';
import type {KbConfigurationSnapshot} from './kb-configuration.ts';
export interface KbIndexSnapshot extends KbConfigurationSnapshot{binding:string;settings:string;inventory:KnowledgeBaseSourcePage|null;indexState:'ready'|'empty';fingerprint:string|null;version:number|null;processing:boolean;documents:number;chunks:number;operation:'refresh'|'reindex'|null;canStart:boolean;canQuery:boolean;reason:string|null}
export interface KbIndexReceipt{owner:string;binding:string;before:KbIndexSnapshot;operation:'refresh'|'reindex';job:KnowledgeBaseRefreshJob}
export interface KbIndexVerification{phase:'pending'|'completed'|'empty'|'failed'|'cancelled'|'unverified';message:string}
export interface KbIndexCheck{verification:KbIndexVerification;current:KbIndexSnapshot|null}
export interface KbIndexResult extends KbIndexCheck{receipt:KbIndexReceipt;readbackError:string|null}
export interface KbIndexRepository{readonly key:string;read(id:string,signal:AbortSignal):Promise<KbIndexSnapshot>;start(before:KbIndexSnapshot,signal:AbortSignal):Promise<KbIndexResult>;check(receipt:KbIndexReceipt,signal:AbortSignal):Promise<KbIndexCheck>;detach():void;retire():void}
export class KbIndexWriteError extends Error{readonly kind:'rejected'|'forbidden'|'conflict'|'uncertain';readonly current:KbIndexSnapshot|null;constructor(kind:KbIndexWriteError['kind'],current:KbIndexSnapshot|null=null){super(kind);this.kind=kind;this.current=current;}}
export const kbIndexUuid=(value:unknown):value is string=>typeof value==='string'&&/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(value);
const count=(value:unknown):value is number=>typeof value==='number'&&Number.isSafeInteger(value)&&value>=0;
export function verifyKbIndex(receipt:KbIndexReceipt,job:KnowledgeBaseRefreshJob,batch:unknown,current:KbIndexSnapshot):KbIndexVerification{
 const unknown:KbIndexVerification={phase:'unverified',message:'The index job is known, but its current publication could not be verified. Check current state without resubmitting.'};
 let tenant:unknown;try{tenant=JSON.parse(receipt.owner);}catch{return unknown;}if(!Array.isArray(tenant)||!kbIndexUuid(job.job_id)||job.job_id!==receipt.job.job_id||job.kb_id!==receipt.before.detail.id||!record(batch)||batch.id!==job.job_id||!record(batch.metadata)||batch.metadata.tenant_id!==tenant[0]||batch.metadata.operation!=='kb_'+receipt.operation||!record(batch.metadata.config)||batch.metadata.config.kb_id!==job.kb_id||!sameKbAvailabilityBinding(receipt.before.detail,current.detail)||receipt.binding!==current.binding)return unknown;
 if(job.status==='queued'||job.status==='processing')return{phase:'pending',message:'The service returned an index job. Processing is still pending; existing results may use the prior index.'};
 if(job.status==='failed'||job.status==='cancelled')return{phase:job.status,message:job.status==='failed'?'The index job failed. Review current readiness before a new action.':'The index job was cancelled. Review current readiness before a new action.'};
 if(job.status!=='completed'||batch.status!=='completed'||job.progress.percent!==100||job.progress.processed!==1||job.progress.total!==1||!job.result||!count(job.result.documents_indexed)||!count(job.result.chunks_indexed)||receipt.before.settings!==current.settings||current.processing||current.requiresReindex||current.requiresRefresh||current.documents!==job.result.documents_indexed||current.chunks!==job.result.chunks_indexed)return unknown;
 if(receipt.operation==='refresh'){
  if(current.indexState!=='ready'||!current.fingerprint||!current.version||current.version<=(receipt.before.version??0)||current.documents<1||current.chunks<1)return unknown;
 }else{
  const versions=batch.metadata.config.source_versions,inventory=current.inventory;if(!Array.isArray(versions)||!versions.length||!inventory||inventory.has_more||inventory.next_cursor!==null||inventory.total_count!==inventory.sources.length||inventory.sources.length!==versions.length||inventory.processing_count!==0)return unknown;const ids=new Set<string>();
  for(const version of versions){if(!record(version)||typeof version.document_id!=='string'||!version.document_id||!kbIndexUuid(version.generation)||ids.has(version.document_id))return unknown;ids.add(version.document_id);const source=inventory.sources.find(source=>source.document_id===version.document_id);if(!source||source.generation!==version.generation||!(source.state==='indexed'&&source.published_generation===source.generation&&source.chunk_count>0||source.state==='empty'&&source.published_generation===null&&source.chunk_count===0))return unknown;}
  if(inventory.sources.filter(source=>source.state==='indexed').length!==current.documents||inventory.sources.reduce((total,source)=>total+source.chunk_count,0)!==current.chunks||current.indexState!==(current.chunks?'ready':'empty'))return unknown;
 }
 return{phase:current.chunks?'completed':'empty',message:current.chunks?'Index job completed. Current settings and index readiness are independently verified. You can deliberately rerun the current query.':'Index job completed with no indexed content. Current sources were verified; no retrieval was run.'};
}

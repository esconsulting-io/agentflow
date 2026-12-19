import {kbAvailabilityRecord as record} from './kb-availability.ts';
import type {KnowledgeBaseSourceResponse as KnowledgeBaseSource,KnowledgeBaseSourcesResponse as KnowledgeBaseSourcePage} from '@es-agentflow/sdk';
import type {KbAvailabilitySnapshot} from './kb-availability.ts';
export interface KbReplacementSnapshot{detail:KbAvailabilitySnapshot;binding:string;inventory:KnowledgeBaseSourcePage|null;canReplace:boolean;reason:string|null}
export interface KbReplacementExpected{kbId:string;jobId:string;actor:string;tenant:string;target:{document_id:string;generation:string};fileName:string;sizeBytes:number}
export interface KbReplacementVerification{phase:'pending'|'completed'|'empty'|'failed'|'cancelled'|'unverified';message:string}
export interface KbReplacementReceipt{expected:KbReplacementExpected;owner:string;binding:string;before:KbAvailabilitySnapshot;fileName:string;sizeBytes:number}
export interface KbReplacementResult{receipt:KbReplacementReceipt;verification:KbReplacementVerification;readbackError:string|null}
export interface KbReplacementRepository{readonly key:string;read(id:string,signal:AbortSignal):Promise<KbReplacementSnapshot>;replace(before:KbReplacementSnapshot,source:KnowledgeBaseSource,file:File,signal:AbortSignal):Promise<KbReplacementResult>;check(receipt:KbReplacementReceipt,signal:AbortSignal):Promise<KbReplacementVerification>;detach():void;retire():void}
export class KbReplacementWriteError extends Error{readonly kind:'rejected'|'forbidden'|'conflict'|'uncertain';readonly current:KbReplacementSnapshot|null;constructor(kind:KbReplacementWriteError['kind'],current:KbReplacementSnapshot|null=null){super(kind);this.kind=kind;this.current=current;}}
const exact=(value:unknown):value is string=>typeof value==='string'&&Boolean(value)&&value===value.trim()&&!/[\u0000-\u001f\u007f]/.test(value);
const uuid=(value:unknown):value is string=>exact(value)&&/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(value);
const count=(value:unknown):value is number=>typeof value==='number'&&Number.isSafeInteger(value)&&value>=0;
function inventory(value:unknown,kbId:string){
 if(!record(value)||value.kb_id!==kbId||!Array.isArray(value.sources)||value.sources.length>10000||value.total_count!==value.sources.length||value.has_more!==false||value.next_cursor!==null||!count(value.processing_count)||value.processing_count>value.sources.length)return null;
 const sources:{id:string;generation:string;state:string;published:string|null;chunks:number;name:string|null;size:number|null}[]=[],ids=new Set<string>();
 for(const row of value.sources){if(!record(row)||!exact(row.document_id)||!uuid(row.generation)||!['uploaded','queued','processing','indexed','empty','failed','removed'].includes(String(row.state))||row.published_generation!==null&&!uuid(row.published_generation)||!count(row.chunk_count)||row.original_filename!==null&&typeof row.original_filename!=='string'||row.size_bytes!==null&&!count(row.size_bytes)||ids.has(row.document_id))return null;ids.add(row.document_id);sources.push({id:row.document_id,generation:row.generation,state:String(row.state),published:row.published_generation,chunks:row.chunk_count,name:row.original_filename,size:row.size_bytes});}
 return sources;
}
/** A known owned batch checkpoint binds the new source; filenames never establish replacement identity. */
export function verifyKbReplacement(expected:KbReplacementExpected,batch:unknown,output:unknown,sources:unknown):KbReplacementVerification{
 const unverified:KbReplacementVerification={phase:'unverified',message:'Replacement is accepted, but its result could not be verified. Check current state without repeating the upload.'};
 if(!uuid(expected.kbId)||!uuid(expected.jobId)||!exact(expected.actor)||!exact(expected.tenant)||!exact(expected.target.document_id)||!uuid(expected.target.generation)||typeof expected.fileName!=='string'||!expected.fileName||!count(expected.sizeBytes)||!record(batch)||batch.id!==expected.jobId||batch.created_by_user_id!==expected.actor||!record(batch.metadata)||batch.metadata.tenant_id!==expected.tenant||batch.metadata.operation!=='kb_ingest'||!record(batch.metadata.config)||batch.metadata.config.kb_id!==expected.kbId)return unverified;
 if(['queued','processing','submitted'].includes(String(batch.status)))return{phase:'pending',message:'Replacement accepted. Ingestion is still pending; the original may remain in use.'};
 if(batch.status==='failed')return{phase:'failed',message:'Replacement ingestion failed. Review current sources before choosing a new action.'};
 if(batch.status==='cancelled')return{phase:'cancelled',message:'Replacement ingestion was cancelled. Review current sources before choosing a new action.'};
 if(batch.status!=='completed'||!record(batch.progress)||batch.progress.processed!==1||batch.progress.total!==1||batch.progress.percent!==100||batch.failed_items!==0||!count(batch.empty_items)||!count(batch.indexed_items)||batch.empty_items+batch.indexed_items!==1)return unverified;
 if(!record(output)||output.id!==expected.jobId||output.status!=='completed'||output.offset!==0||output.total!==1||output.has_more!==false||output.next_offset!==null||!Array.isArray(output.results)||output.results.length!==1)return unverified;
 const item=output.results[0];if(!record(item)||item.index!==0||item.status!=='completed'||item.error!==null||!record(item.input)||!record(item.input.source_version)||!exact(item.input.source_version.document_id)||!uuid(item.input.source_version.generation)||item.input.source_version.document_id===expected.target.document_id||!record(item.result)||item.result.document_id!==item.input.source_version.document_id||!exact(item.result.file_hash)||!/^[0-9a-f]{64}$/.test(item.result.file_hash)||!count(item.result.chunk_count))return unverified;
 const checkpoint=item.input.source_version,current=inventory(sources,expected.kbId);if(!current)return unverified;const published=current.find(source=>source.id===checkpoint.document_id),original=current.find(source=>source.id===expected.target.document_id);
 if(!published||published.generation!==checkpoint.generation||published.chunks!==item.result.chunk_count||published.name!==expected.fileName||published.size!==expected.sizeBytes)return unverified;
 if(batch.empty_items===1&&batch.indexed_items===0&&item.result.status==='skipped_empty'&&item.result.chunk_count===0&&published.state==='empty'&&published.published===null&&original&&original.generation===expected.target.generation&&original.state!=='removed')return{phase:'empty',message:'The replacement had no extractable content. The original is retained.'};
 if(batch.indexed_items===1&&batch.empty_items===0&&['added','updated'].includes(String(item.result.status))&&item.result.chunk_count>0&&published.state==='indexed'&&published.published===published.generation&&!original)return{phase:'completed',message:'Replacement indexed and verified. The original is no longer in the active source inventory.'};
 return unverified;
}

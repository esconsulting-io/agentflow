import {uploadKbDocumentsApiV1KnowledgeBasesKnowledgeBaseIdDocumentsPost,type KnowledgeBaseSourcesResponse as KnowledgeBaseSourcePage} from '@es-agentflow/sdk';
import {readKbSourceInventory} from './sdk-kb-source-inventory.ts';
import {createSdkKbCatalogSession} from './sdk-kb-catalog-session.ts';
import {KbAvailabilitySessionError,kbAvailabilityRecord as record,sameKbAvailabilityBinding} from './kb-availability.ts';
import {KbReplacementWriteError,verifyKbReplacement,type KbReplacementRepository,type KbReplacementReceipt,type KbReplacementSnapshot,type KbReplacementResult} from './kb-replacement.ts';
type Operation=Parameters<Parameters<ReturnType<typeof createSdkKbCatalogSession>['run']>[1]>[0];
const uuid=(value:unknown):value is string=>typeof value==='string'&&/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(value);
function ownerPair(owner:string){const pair:unknown=JSON.parse(owner);if(!Array.isArray(pair)||pair.length!==2||pair.some(value=>typeof value!=='string'||!value))throw new KbAvailabilitySessionError();return{tenant:String(pair[0]),actor:String(pair[1])};}
function untracked(error:unknown){return record(error)&&error.status_code===409&&record(error.body)&&record(error.body.detail)&&error.body.detail.code==='source_inventory_untracked';}
export function createSdkKbReplacementRepository(options:Parameters<typeof createSdkKbCatalogSession>[0]):KbReplacementRepository{
 const session=createSdkKbCatalogSession(options),binding=JSON.stringify([options.providerId,session.scope?.path??[]]);
 async function read(op:Operation,id:string):Promise<KbReplacementSnapshot>{
  const {raw,value:detail}=await op.readRaw(id);if(!record(raw))throw Error('Knowledge base metadata could not be verified.');const owner=detail.ownerScope,selected=op.scope?.scope,own=selected?owner!==null&&owner.provider===selected.provider&&owner.scope_type===selected.scope_type&&owner.scope_id===selected.scope_id:owner===null;
  let inventory:KnowledgeBaseSourcePage|null=null,reason:string|null=null;
  if(!['file','pdf','docx','powerpoint','excel'].includes(String(raw.source_type))||raw.vector_db_type!=='pgvector')reason='This knowledge base does not support retained file replacement.';
  else{try{inventory=await readKbSourceInventory(op.request,id);}catch(error){op.assertActive();if(!untracked(error))throw error;reason='Original files need reconciliation before replacement is available.';}}
  if(!reason&&!own)reason='Open the owning context to replace an original file.';if(!reason&&!detail.editable)reason='Current edit authority is required to replace an original file.';if(!reason&&inventory?.processing_count)reason='File ingestion is already in progress. Refresh sources after it finishes.';
  return{detail,binding,inventory,canReplace:!reason&&inventory!==null,reason};
 }
 async function check(op:Operation,receipt:KbReplacementReceipt){
  if(binding!==receipt.binding)throw Error('Return to the original context to check this replacement.');if(op.owner!==receipt.owner){session.retire();throw new KbAvailabilitySessionError();}const current=await op.read(receipt.expected.kbId);if(!sameKbAvailabilityBinding(receipt.before,current))throw Error('The original knowledge base binding changed.');
  const batch=await op.batches.retrieve(receipt.expected.jobId);if(batch.status!=='completed')return verifyKbReplacement(receipt.expected,batch,null,null);const [output,inventory]=await Promise.all([op.batches.output(receipt.expected.jobId,{limit:2}),readKbSourceInventory(op.request,receipt.expected.kbId)]);return verifyKbReplacement(receipt.expected,batch,output,inventory);
 }
 async function replace(before:KbReplacementSnapshot,source:Parameters<KbReplacementRepository['replace']>[1],file:File,signal:AbortSignal):Promise<KbReplacementResult>{
  session.active(signal);const original=before.inventory?.sources.find(item=>item.document_id===source.document_id);if(!before.canReplace||binding!==before.binding||!original||JSON.stringify(original)!==JSON.stringify(source)||!['indexed','empty','failed'].includes(source.state)||!(file instanceof File))throw new KbReplacementWriteError('rejected');
  try{return await session.run(signal,async op=>{try{
   if(op.owner!==before.detail.owner){session.retire();throw new KbAvailabilitySessionError();}const current=await read(op,before.detail.id);if(!current.canReplace)throw new KbReplacementWriteError('forbidden',current);const target=current.inventory?.sources.find(item=>item.document_id===source.document_id);if(!sameKbAvailabilityBinding(before.detail,current.detail)||before.detail.updatedAt!==current.detail.updatedAt||before.detail.available!==current.detail.available||!target||JSON.stringify(target)!==JSON.stringify(source))throw new KbReplacementWriteError('conflict',current);
   const ack=(await uploadKbDocumentsApiV1KnowledgeBasesKnowledgeBaseIdDocumentsPost({...op.request(),path:{knowledge_base_id:before.detail.id},body:{files:[file],replacement:JSON.stringify({document_id:source.document_id,generation:source.generation})}})).data;if(ack.kb_id!==before.detail.id||!uuid(ack.job_id)||ack.files_queued!==1||ack.status!=='queued')throw new KbReplacementWriteError('uncertain');const pair=ownerPair(op.owner),receipt:KbReplacementReceipt={owner:op.owner,binding,before:structuredClone(before.detail),expected:{kbId:ack.kb_id,jobId:ack.job_id,...pair,target:{document_id:source.document_id,generation:source.generation},fileName:file.name,sizeBytes:file.size},fileName:file.name,sizeBytes:file.size};
   try{return{receipt,verification:await check(op,receipt),readbackError:null};}catch{session.active(signal);return{receipt,verification:{phase:'unverified',message:'Replacement accepted. Its saved job and source state need verification.'},readbackError:'Couldn’t check the accepted replacement. No upload was repeated.'};}
  }catch(error){session.active(signal);if(error instanceof KbReplacementWriteError)throw error;throw new KbReplacementWriteError(op.outcome);}});}catch(error){if(error instanceof KbReplacementWriteError||error instanceof KbAvailabilitySessionError)throw error;session.active(signal);throw new KbReplacementWriteError('rejected');}
 }
 return{key:session.key,detach:session.detach,retire:session.retire,read:(id,signal)=>session.run(signal,op=>read(op,id)),replace,check:(receipt,signal)=>session.run(signal,op=>check(op,receipt))};
}

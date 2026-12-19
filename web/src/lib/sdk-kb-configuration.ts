import {updateKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdPatch} from '@es-agentflow/sdk';
import {createSdkKbCatalogSession} from './sdk-kb-catalog-session.ts';
import {KbAvailabilitySessionError,sameKbAvailabilityBinding} from './kb-availability.ts';
import {KbConfigurationWriteError,kbConfigurationChanges,kbConfigurationMatches,parseKbConfiguration,type KbConfigurationRepository,type KbConfigurationSnapshot,type KbConfigurationDraft,type KbConfigurationResult} from './kb-configuration.ts';
export function createSdkKbConfigurationRepository(options:Parameters<typeof createSdkKbCatalogSession>[0]):KbConfigurationRepository{
 const session=createSdkKbCatalogSession(options);
 type Operation=Parameters<Parameters<typeof session.run>[1]>[0];
 const parse=(op:Operation,raw:unknown)=>{const detail=op.parse(raw),owner=detail.ownerScope,selected=op.scope?.scope,own=selected?owner!==null&&owner.provider===selected.provider&&owner.scope_type===selected.scope_type&&owner.scope_id===selected.scope_id:owner===null;return parseKbConfiguration(raw,detail,own);};
 const read=async(op:Operation,id:string)=>{const {raw}=await op.readRaw(id);return parse(op,raw);};
 async function save(before:KbConfigurationSnapshot,draft:KbConfigurationDraft,signal:AbortSignal):Promise<KbConfigurationResult>{
  session.active(signal);const {patch,errors}=kbConfigurationChanges(before,draft);if(!before.canSave||Object.keys(errors).length||!Object.keys(patch).length)throw new KbConfigurationWriteError('rejected');
  let started=false;try{return await session.run(signal,async op=>{started=true;try{
   if(op.owner!==before.detail.owner){session.retire();throw new KbAvailabilitySessionError();}const current=await read(op,before.detail.id);if(!current.canSave)throw new KbConfigurationWriteError('forbidden',current);if(!sameKbAvailabilityBinding(before.detail,current.detail)||before.detail.updatedAt!==current.detail.updatedAt||before.detail.available!==current.detail.available||before.sourceType!==current.sourceType||JSON.stringify(before.values)!==JSON.stringify(current.values))throw new KbConfigurationWriteError('conflict',current);
   const ack=parse(op,(await updateKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdPatch({...op.request(),path:{knowledge_base_id:before.detail.id},body:patch})).data);if(!sameKbAvailabilityBinding(before.detail,ack.detail)||ack.sourceType!==before.sourceType||!kbConfigurationMatches(ack,patch))throw new KbConfigurationWriteError('uncertain');
   let checked:KbConfigurationSnapshot|null=null,readbackError:string|null=null;try{checked=await read(op,before.detail.id);if(!sameKbAvailabilityBinding(ack.detail,checked.detail)||checked.sourceType!==before.sourceType||!kbConfigurationMatches(checked,patch))throw Error('Saved configuration changed.');}catch{session.active(signal);checked=null;readbackError='Configuration accepted. The latest saved values could not be verified.';}return{ack,current:checked,readbackError};
  }catch(error){session.active(signal);if(error instanceof KbConfigurationWriteError)throw error;throw new KbConfigurationWriteError(op.outcome);}});}catch(error){if(started)throw error;session.active(signal);throw new KbConfigurationWriteError('rejected');}
 }
 return{key:session.key,detach:session.detach,retire:session.retire,read:(id,signal)=>session.run(signal,op=>read(op,id)),save};
}

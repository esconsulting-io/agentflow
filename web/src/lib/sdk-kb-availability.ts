import {updateKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdPatch} from '@es-agentflow/sdk';
import {createSdkKbCatalogSession} from './sdk-kb-catalog-session.ts';
import {KbAvailabilitySessionError,KbAvailabilityWriteError,sameKbAvailabilityBinding,type KbAvailabilityRepository,type KbAvailabilitySnapshot,type KbAvailabilityResult} from './kb-availability.ts';
export {retireSdkKbCatalogSession as retireSdkKbAvailabilitySession} from './sdk-kb-catalog-session.ts';
/** Alpha metadata PATCH returns a full catalog detail, not the old SDK update receipt. */
export function createSdkKbAvailabilityRepository(options:Parameters<typeof createSdkKbCatalogSession>[0]):KbAvailabilityRepository{
 const session=createSdkKbCatalogSession(options);
 async function change(before:KbAvailabilitySnapshot,available:boolean,signal:AbortSignal):Promise<KbAvailabilityResult>{
  session.active(signal);if(!before.canChange||typeof available!=='boolean'||before.available===available)throw new KbAvailabilityWriteError('rejected');
  let started=false;try{return await session.run(signal,async op=>{started=true;try{
   if(op.owner!==before.owner){session.retire();throw new KbAvailabilitySessionError();}const current=await op.read(before.id);if(!current.canChange)throw new KbAvailabilityWriteError('forbidden',current);if(!sameKbAvailabilityBinding(before,current)||current.updatedAt!==before.updatedAt||current.available!==before.available)throw new KbAvailabilityWriteError('conflict',current);
   const ack=op.parse((await updateKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdPatch({...op.request(),path:{knowledge_base_id:before.id},body:{available}})).data);if(!sameKbAvailabilityBinding(before,ack)||ack.available!==available)throw new KbAvailabilityWriteError('uncertain');let checked:KbAvailabilitySnapshot|null=null,readbackError:string|null=null;
   try{checked=await op.read(before.id);if(!sameKbAvailabilityBinding(ack,checked)||checked.available!==available)throw Error('Availability changed after acknowledgment.');}catch{session.active(signal);checked=null;readbackError='Availability change accepted. The latest saved value could not be verified.';}session.active(signal);return{ack,current:checked,readbackError};
  }catch(error){session.active(signal);if(error instanceof KbAvailabilityWriteError)throw error;throw new KbAvailabilityWriteError(op.outcome);}});}catch(error){if(started)throw error;session.active(signal);throw new KbAvailabilityWriteError('rejected');}
 }
 return{key:session.key,detach:session.detach,retire:session.retire,read:(id,signal)=>session.run(signal,op=>op.read(id)),change};
}

import { parseArtifact, parseArtifactTypeDetail as parseArtifactType } from "./responses/artifacts.ts";
import type {ArtifactDraftPersistence} from './artifacts-repository';
import type {ArtifactAuthoringIntent,ArtifactAuthoringRequest,ArtifactDraftOccurrence,ArtifactRendererLiteral} from './artifact-authoring';
import {ArtifactWriteError} from './artifacts.ts';
import {artifactDraftContent,artifactDraftMatches,artifactSavedId,readArtifactDraft} from './artifact-drafts.ts';
type Call=(view:string,body:Record<string,unknown>,request:ArtifactAuthoringRequest)=>Promise<unknown>;
export function createDemoArtifactsAuthoring(call:Call):ArtifactDraftPersistence{
 const created=new Map<string,{id:string;name:string}>(),unknownDrafts=new Map<string,ArtifactRendererLiteral>(),unknownTypes=new Set<string>(),sends=new Map<string,Promise<{conversationId:string}>>();
 const check=(request:ArtifactAuthoringRequest)=>{request.signal?.throwIfAborted();if(request.cancelled)throw Error('Artifact authoring was cancelled.');};
 const key=(intent:ArtifactAuthoringIntent,occurrence:ArtifactDraftOccurrence)=>JSON.stringify([intent.id,intent.contextKey,occurrence.artifactId,occurrence.conversationId]);
 async function read(intent:ArtifactAuthoringIntent,occurrence:ArtifactDraftOccurrence,request:ArtifactAuthoringRequest){check(request);const raw=await call('draft',{intent,artifactId:occurrence.artifactId},request);check(request);const artifact=parseArtifact(raw),id=key(intent,occurrence);
  const current=readArtifactDraft(artifact,occurrence,{edit:true,save:true},created.get(id)??null),attempted=unknownDrafts.get(id);if(attempted&&!artifactDraftMatches(current.draft,attempted))throw Error('Saved draft state does not match these edits yet. Your edits are retained; check again.');unknownDrafts.delete(id);
  if(current.finalized&&(artifactSavedId(artifact)||created.has(id))){const type=parseArtifactType(await call('draft-type',{intent,artifactId:occurrence.artifactId},request));created.set(id,{id:type.id,name:type.name});unknownTypes.delete(id);return{...current,savedType:{id:type.id,name:type.name}};}if(unknownTypes.has(id))throw Error('Artifact finalization is still unconfirmed. Check saved artifact state before saving again.');return current;
 }
 return{
  send(intent,conversationId,message,publish,request){check(request);const id=intent.id+':'+message.id,previous=sends.get(id);if(previous)return previous;const result=(async()=>{
   const response=await call('authoring-send',{intent,conversationId,message},request) as {conversationId:string;text:string;artifacts:unknown[]};check(request);
   if(!response||typeof response.conversationId!=='string'||!Array.isArray(response.artifacts))throw Error('Artifact conversation could not be verified.');
   publish({kind:'conversation',conversationId:response.conversationId});publish({kind:'text',text:response.text,complete:true});
   for(const raw of response.artifacts){const artifact=parseArtifact(raw);publish({kind:'occurrence',occurrence:readArtifactDraft(artifact,{artifactId:artifact.id,conversationId:response.conversationId,attemptId:message.id,occurrenceId:response.conversationId+':'+artifact.id},{edit:true,save:true})});}return{conversationId:response.conversationId};
  })();sends.set(id,result);return result;},
  read,
  async save(intent,occurrence,draft,request){const id=key(intent,occurrence);let attempted=false;if(unknownDrafts.has(id))return{status:'unknown',message:'Check saved draft state before saving again.'};try{
   const current=await read(intent,occurrence,request);if(current.revision!==occurrence.revision)return{status:'conflict',message:'The saved draft changed. Reload current values before saving.'};if(current.finalized)return{status:'rejected',message:'This draft is read only.'};
   const content=artifactDraftContent(current.content,draft);attempted=true;await call('save-draft',{intent,artifactId:current.artifactId,content},request);const accepted=await read(intent,current,request);
   if(!artifactDraftMatches(accepted.draft,draft))throw new ArtifactWriteError(false);return{status:'saved',occurrence:accepted};
  }catch(error){if(!attempted||error instanceof ArtifactWriteError&&error.definite)return{status:'rejected',message:'Could not save the artifact draft. Your edits are retained.'};unknownDrafts.set(id,{...draft});return{status:'unknown',message:'The draft may have saved. Check saved draft state before saving again.'};}},
  async discard(intent,occurrence,request){
   const current=await read(intent,occurrence,request);
   if(!current.canEdit||current.revision!==occurrence.revision)throw Error('Draft changed before discard.');
   await call('discard-draft',{intent,artifactId:current.artifactId},request);
   return read(intent,current,request);
  },
  async finalize(intent,occurrence,request){const id=key(intent,occurrence);if(unknownTypes.has(id))return{status:'unknown',message:'Check saved artifact state before saving again.'};try{
   const current=await read(intent,occurrence,request),known=current.savedType??created.get(id);if(known)return{status:'saved',type:known,occurrence:current};
   if(current.revision!==occurrence.revision)return{status:'rejected',message:'The saved draft changed. Reload current values before saving.'};
   const type=parseArtifactType(await call('finalize-draft',{intent,artifactId:occurrence.artifactId},request));created.set(id,{id:type.id,name:type.name});const accepted=await read(intent,current,request);return{status:'saved',type:{id:type.id,name:type.name},occurrence:accepted};
  }catch(error){if(error instanceof ArtifactWriteError&&error.definite)return{status:'rejected',message:'Could not save the artifact type. Try again.'};unknownTypes.add(id);return{status:'unknown',message:'The artifact may have saved. Check saved artifact state before saving again.'};}},
  async assign(intent,type,request){try{if(await call('read-assignment',{intent,type},request)!==true)await call('assign-type',{intent,type},request);if(await call('read-assignment',{intent,type},request)!==true)throw new ArtifactWriteError(false);return{status:'assigned'};}catch(error){return error instanceof ArtifactWriteError&&error.definite?{status:'rejected',message:'The artifact is saved, but its agent assignment failed.'}:{status:'unknown',message:'The artifact is saved. Check its agent assignment before trying again.'};}},
 };
}

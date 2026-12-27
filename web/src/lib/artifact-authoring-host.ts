import {authorableRendererNodes} from '@es-agentflow/acorn-ui-core';
import {artifactsContextKey,artifactsPath} from './artifacts.ts';
import type {ArtifactsHost} from './artifacts';
import type {ArtifactsRepository} from './artifacts-repository';
import type {ArtifactAuthoringHost,ArtifactAuthoringIntent,ArtifactAuthoringRequest,ArtifactDraftOccurrence} from './artifact-authoring';
import type {WorkspaceContext} from './workspace-scope';
import {toRaw} from 'vue';

const rendererGuidance = `Use only these viewer components: ${authorableRendererNodes.join(', ')}. For responses use Form (title, submit_label) with Input children (type, label, required). Use Input type="checkbox" for checkboxes. The Input id is the answer key. Use the built-in submit. Buttons support copy or /artifacts/{artifact_id}/call-agent. For display-only values use Text.`;

export function createArtifactAuthoringIntent(context:WorkspaceContext,host:ArtifactsHost,seed:{label:string;description:string},origin=artifactsPath):ArtifactAuthoringIntent{
 const label=seed.label.trim(),description=seed.description.trim();
 if(!label||!description||host.state!=='ready'||host.canManage!==true||!host.canCreate)throw Error('Artifact design access could not be verified.');
 const captured={provider:structuredClone(toRaw(context.provider)),path:context.path?structuredClone(toRaw(context.path)):null};
 return Object.freeze({id:crypto.randomUUID(),contextKey:artifactsContextKey(captured),context:captured,tenantId:host.tenantId,preferredAgentId:host.mainAgentId,origin,seed:Object.freeze({label,description}),prompt:`Design a reusable artifact type.\nName: ${label}\nDescription: ${description}\nInclude representative example content.\n${rendererGuidance}`});
}
export function createArtifactAuthoringHost(repository:ArtifactsRepository,returnToArtifacts:(intent:ArtifactAuthoringIntent,request:ArtifactAuthoringRequest)=>Promise<void>):ArtifactAuthoringHost{
 const persistence=repository.authoring;if(!persistence)throw Error('Artifact authoring is unavailable in this workspace.');
 const recorded=new Map<string,{occurrence:ArtifactDraftOccurrence;type:{id:string;name:string}}>();
 return{
  send:(...args)=>persistence.send(...args),read:(...args)=>persistence.read(...args),save:(...args)=>persistence.save(...args),discard:(...args)=>persistence.discard(...args),finalize:(...args)=>persistence.finalize(...args),assign:(...args)=>persistence.assign(...args),
  async record(intent,occurrence,type,request){
   const accepted=await persistence.read(intent,occurrence,request);
   if(accepted.savedType?.id!==type.id||accepted.savedType.name!==type.name)throw Error('The saved artifact could not be reconciled with this conversation.');
   recorded.set(intent.id,{occurrence:accepted,type:{...type}});
  },
  async returnToArtifacts(intent,request){
   const receipt=recorded.get(intent.id);if(!receipt)throw Error('Reconcile the saved artifact before returning to Artifacts.');
   const current=await persistence.read(intent,receipt.occurrence,request);
   if(request.cancelled||current.savedType?.id!==receipt.type.id||current.savedType.name!==receipt.type.name)throw Error('The original artifact authoring session could not be verified.');
   await returnToArtifacts(intent,request);
  },
 };
}

import { authoringArtifacts, authoringConversation, authoringEvents } from './core-authoring.ts';
import { parseArtifact, parseArtifactStateUpdateResult } from "./responses/artifacts.ts";
import { AgentFlowError } from "./responses/errors.ts";
import type { Artifact } from "./responses/artifacts.ts";
import {
  getArtifactApiV1ArtifactsArtifactIdGet,
  updateArtifactContentApiV1ArtifactsArtifactIdContentPatch, updateArtifactStateApiV1ArtifactsArtifactIdStatePatch,
} from '@es-agentflow/sdk';
import {skillsContextKey} from './skills.ts';
import {skillsObject} from './sdk-skills-repository.ts';
import type {SdkSkillsRepository,SkillsSdkOperation} from './sdk-skills-repository.ts';
import {parseSkillsAuthoringArtifact,SkillsArtifactWriteError} from './skills-authoring.ts';
import type {SkillsAuthoringArtifact,SkillsAuthoringContent,SkillsAuthoringCreated,SkillsAuthoringHost,SkillsAuthoringIntent,SkillsAuthoringOccurrence} from './skills-authoring.ts';

export interface SdkSkillsAuthoringOptions{repository:SdkSkillsRepository;intent:SkillsAuthoringIntent;onCreated(receipt:SkillsAuthoringCreated,signal:AbortSignal):void|Promise<void>}
const contentKey=(content:SkillsAuthoringContent)=>JSON.stringify([content.name,content.description,content.body,content.tags,content.required_tools,Object.entries(content.files).sort(([a],[b])=>a.localeCompare(b))]);
const revision=(artifact:Artifact)=>JSON.stringify([artifact.content_hash,artifact.updated_at,artifact.content,artifact.state]);
export function createSdkSkillsAuthoringHost(options:SdkSkillsAuthoringOptions):SkillsAuthoringHost{
 const {repository}=options,intent=structuredClone(options.intent),key=skillsContextKey(repository.context),conversations=new Map<string,string>(),occurrences=new Map<string,{conversationId:string;occurrence:SkillsAuthoringOccurrence}>();
 if(intent.contextKey!==key||skillsContextKey(intent.context)!==key||intent.origin.split('?')[0].split('#')[0]!=='/configuration/skills')throw Error('The original Skills authoring intent is invalid.');
 const origin={origin_type:'user_chat' as const,origin_metadata:{surface:'skills_settings',skill_intent_id:intent.id}};
 let latest:string|null=null;
 const sending=new Map<string,Promise<{conversationId:string;text:string;occurrences:SkillsAuthoringOccurrence[]}>>();
 function artifact(value:Artifact,conversationId:string,raw:unknown):SkillsAuthoringArtifact{
  if(!skillsObject(raw)||value.conversation_id!==conversationId||value.artifact_type!=='draft_skill'||!skillsObject(raw.content)||!skillsObject(raw.state))throw Error('The saved skill draft identity could not be verified.');
  const wireVersion=Number.isSafeInteger(raw.version)&&Number(raw.version)>0?Number(raw.version):null,version=wireVersion??(value.updated_at?Date.parse(value.updated_at):null);
  if(!version||!Number.isSafeInteger(version)||version<1)throw Error('The saved skill draft revision is unavailable.');
  const state=structuredClone(value.state),terminal=state.created===true||state.discarded===true||typeof state.skill_id==='string';
  const content={name:'',description:'',body:'',tags:[],files:{},...raw.content,required_tools:raw.content.required_tools??raw.content.requiredTools??[]};
  return parseSkillsAuthoringArtifact({id:value.id,version,type:'draft_skill',content,state,persistable:true,editable:!terminal,sdkSource:{content:structuredClone(raw.content),revision:revision(value),version:wireVersion,updatedAt:value.updated_at??undefined,conversationId}},{artifactId:value.id,type:'draft_skill',version:1,occurrenceId:'read',attemptId:'read'});
 }
 async function read(op:SkillsSdkOperation,id:string,conversationId:string){const value=parseArtifact((await getArtifactApiV1ArtifactsArtifactIdGet({...op.request(),path:{artifact_id:id}})).data);if(value.id!==id)throw Error('Wrong skill draft returned.');return artifact(value,conversationId,op.raw.get('GET /api/v1/artifacts/'+encodeURIComponent(id)));}
 function owner(occurrence:SkillsAuthoringOccurrence){const accepted=occurrences.get(occurrence.artifactId);if(!accepted||accepted.occurrence.occurrenceId!==occurrence.occurrenceId||accepted.conversationId!==latest)throw Error('The skill occurrence belongs to a retired conversation.');return accepted;}
 async function write(value:SkillsAuthoringArtifact,kind:'content'|'state',body:SkillsAuthoringContent|string,signal:AbortSignal){
  const accepted=occurrences.get(value.id);if(!accepted||accepted.conversationId!==latest||!value.sdkSource||value.sdkSource.conversationId!==latest)throw new SkillsArtifactWriteError('The skill artifact owner changed.','rejected');
  let attempted=false;
  try{return await repository.withSdk(signal,'authoring',async op=>{
   const current=await read(op,value.id,accepted.conversationId);if(!current.editable||current.sdkSource?.revision!==value.sdkSource!.revision)throw new SkillsArtifactWriteError('The skill artifact changed. Reload current values.','rejected');
   if(kind==='content'){
    const content=body as SkillsAuthoringContent,envelope={...value.sdkSource!.content,...structuredClone(content)};attempted=true;
    if(!current.sdkSource?.updatedAt)throw new SkillsArtifactWriteError('The saved skill draft timestamp is unavailable.','rejected');parseArtifact((await updateArtifactContentApiV1ArtifactsArtifactIdContentPatch({...op.request(),path:{artifact_id:value.id},body:{content:envelope,expectedUpdatedAt:current.sdkSource.updatedAt}})).data);
    const saved=await read(op,value.id,accepted.conversationId);if(contentKey(saved.content)!==contentKey(content))throw Error('Saved skill draft does not match.');return saved;
   }
   const skillId=String(body),detail=await repository.retrieve(skillId,signal);if(!detail.id||detail.name!==current.content.name)throw new SkillsArtifactWriteError('The created skill identity changed.','rejected');
   attempted=true;parseArtifactStateUpdateResult((await updateArtifactStateApiV1ArtifactsArtifactIdStatePatch({...op.request(),path:{artifact_id:value.id},body:{state:{...current.state,created:true,created_at:new Date().toISOString(),skill_id:skillId}}})).data);
   const saved=await read(op,value.id,accepted.conversationId);if(saved.state.created!==true||saved.state.skill_id!==skillId)throw Error('Created skill marker is not confirmed.');return saved;
  });}catch(error){if(error instanceof SkillsArtifactWriteError)throw error;const rejected=!attempted||error instanceof AgentFlowError&&((error.status_code??0)>=400&&(error.status_code??0)<500&&error.status_code!==408||error.status_code===501);throw new SkillsArtifactWriteError(rejected?'Unable to save the skill artifact.':'The skill artifact write is not confirmed.',rejected?'rejected':'unknown');}
 }
 return{key,
  verifyOwner:signal=>repository.withSdk(signal,'authoring',async()=>{}),
  startNewConversation:signal=>repository.withSdk(signal,'authoring',async op=>{
   const {resourceAuthorId}=op;if(!resourceAuthorId)throw Error('Resource Author is unavailable for Skills authoring.');
   const conversation=await authoringConversation(op.scoped,resourceAuthorId,null,origin);
   if(conversation.agent_id!==resourceAuthorId||!conversation.id)throw Error('The fresh Skills conversation could not be verified.');conversations.set(conversation.id,resourceAuthorId);latest=conversation.id;return conversation.id;
  }),
  async send(conversationId,text,signal){
   if(latest!==conversationId||!conversations.has(conversationId))throw Error('The original Skills conversation changed.');if(sending.has(conversationId))return sending.get(conversationId)!;
   let terminalFailure=false;
   const pending=repository.withSdk(signal,'authoring',async op=>{
    const {resourceAuthorId}=op;if(!resourceAuthorId||resourceAuthorId!==conversations.get(conversationId))throw Error('Resource Author is unavailable for the original Skills conversation.');const conversation=await authoringConversation(op.scoped,resourceAuthorId,conversationId,origin);if(conversation.id!==conversationId||conversation.agent_id!==resourceAuthorId)throw Error('Wrong Skills conversation.');
    let textResult='',complete=false,attemptId=crypto.randomUUID() as string;
    for await(const event of authoringEvents(op.scoped,resourceAuthorId,conversationId,text,attemptId,origin)){
     if(latest!==conversationId)throw Error('The Skills conversation retired.');const root=event.parent_call_id===null&&(event.root_call_id===null||event.root_call_id===event.call_id);
     if(!root)continue;if(event.call_id)attemptId=event.root_call_id??event.call_id;
     if(event.type==='text_delta'&&typeof event.text==='string')textResult+=event.text;
     if(event.type==='error'||event.type==='run_cancelled'){terminalFailure=true;throw Error('The skill response did not complete. Check the conversation before sending again.');}
     if(event.type==='final_response'){if(event.text)textResult=event.text;complete=true;}
    }
    if(!complete)throw Error('The skill response is not confirmed. Check the conversation before sending again.');
    const values=await authoringArtifacts(op.scoped,conversationId),raw=op.raw.get('GET /api/v1/conversations/'+encodeURIComponent(conversationId)+'/artifacts');if(!Array.isArray(raw))throw Error('Skill draft occurrences are unavailable.');
    if(values.length&&!values.some(value=>value.artifact_type==='draft_skill'))throw Error('The response emitted a different artifact type instead of a saved draft_skill. No skill was created.');
    const result:SkillsAuthoringOccurrence[]=[];
    for(const value of values.filter(value=>value.artifact_type==='draft_skill')){const original=raw.find(row=>skillsObject(row)&&row.id===value.id),draft=artifact(value,conversationId,original),occurrence:SkillsAuthoringOccurrence={artifactId:value.id,version:draft.version,type:'draft_skill',occurrenceId:conversationId+':'+value.id,attemptId};occurrences.set(value.id,{conversationId,occurrence});result.push(occurrence);}
    return{conversationId,text:textResult,occurrences:result};
   });sending.set(conversationId,pending);
   try{const result=await pending;sending.delete(conversationId);return result;}catch(error){if(terminalFailure)sending.delete(conversationId);throw error;}
  },
  read:(occurrence,signal)=>{const accepted=owner(occurrence);return repository.withSdk(signal,'authoring',async op=>{const value=await read(op,occurrence.artifactId,accepted.conversationId);if(value.version<occurrence.version)throw Error('The skill artifact read is stale.');return value;});},
  actions:{save:(value,content,signal)=>write(value,'content',content,signal),record:(value,id,signal)=>write(value,'state',id,signal),create:(content,signal)=>repository.create(content,signal),
   async confirmSkill(id,name,signal){const detail=id?await repository.retrieve(id,signal):await repository.findByName(name,signal);if(detail.name!==name||id&&detail.id!==id)throw Error('Wrong created skill returned.');return{detail,files:Object.fromEntries(await Promise.all(detail.files.map(async file=>[file.path,await repository.content(detail.id,file.path,signal)])))};},
   async returnToSkills(receipt,signal){await repository.withSdk(signal,'authoring',async()=>{});const confirmed=await repository.retrieve(receipt.id,signal);if(confirmed.name!==receipt.name)throw Error('The original created skill changed.');await options.onCreated(receipt,signal);},
  },
 };
}

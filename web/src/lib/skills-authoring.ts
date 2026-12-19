import type{WorkspaceContext}from'./workspace-scope.ts';
import{skillDraftValidation}from'@esconsulting-io/acorn-ui-core';
import type{SkillsDetail}from'./skills.ts';
export const SKILLS_AUTHORING_PROMPT='Help me design a new skill. I will describe when it should be used, representative requests, and any important constraints.';
export const SKILLS_AUTHORING_PREFILL='skill-create-via-chat';
export interface SkillsAuthoringContent{name:string;description:string;body:string;tags:string[];required_tools:string[];files:Record<string,string>}
export interface SkillsAuthoringOccurrence{artifactId:string;version:number;type:'draft_skill';occurrenceId:string;attemptId:string}
export interface SkillsAuthoringArtifact{id:string;version:number;type:'draft_skill';content:SkillsAuthoringContent;state:Record<string,unknown>;persistable:boolean;editable:boolean;sdkSource?:{content:Record<string,unknown>;revision:string;version:number|null;updatedAt?:string;conversationId:string}}
export interface SkillsAuthoringIntent{readonly id:string;readonly contextKey:string;readonly context:WorkspaceContext;readonly origin:string;readonly prompt:typeof SKILLS_AUTHORING_PROMPT;readonly prefill:typeof SKILLS_AUTHORING_PREFILL;readonly autoSend:true}
export interface SkillsAuthoringHost{
 readonly key:string;
 startNewConversation(signal:AbortSignal):Promise<string>;
 send(conversationId:string,text:string,signal:AbortSignal):Promise<{conversationId:string;text:string;occurrences:SkillsAuthoringOccurrence[]}>;
 read(occurrence:SkillsAuthoringOccurrence,signal:AbortSignal):Promise<SkillsAuthoringArtifact>;
 verifyOwner?(signal:AbortSignal):Promise<void>;
 readonly actions?:SkillsAuthoringActions;
}
export interface SkillsAuthoringCreated{id:string;name:string}
export interface SkillsAuthoringActions{
 save(artifact:SkillsAuthoringArtifact,content:SkillsAuthoringContent,signal:AbortSignal):Promise<SkillsAuthoringArtifact>;
 record(artifact:SkillsAuthoringArtifact,skillId:string,signal:AbortSignal):Promise<SkillsAuthoringArtifact>;
 readonly create?: (content:SkillsAuthoringContent,signal:AbortSignal)=>Promise<SkillsDetail>;
 confirmSkill(id:string|null,name:string,signal:AbortSignal):Promise<{detail:SkillsDetail;files:Record<string,string>}>;
 returnToSkills(receipt:SkillsAuthoringCreated,signal:AbortSignal):Promise<void>;
}
export class SkillsArtifactWriteError extends Error{readonly outcome:'rejected'|'unknown';constructor(message:string,outcome:'rejected'|'unknown'){super(message);this.outcome=outcome;}}
export interface SkillsAuthoringBridge{launch(intent:SkillsAuthoringIntent,host:SkillsAuthoringHost):Promise<void>}
export interface SkillsAuthoringForm{name:string;description:string;body:string;tags:string;requiredTools:string;files:Record<string,string>}
export function skillsAuthoringForm(content:SkillsAuthoringContent):SkillsAuthoringForm{return{name:content.name,description:content.description,body:content.body,tags:content.tags.join(', '),requiredTools:content.required_tools.join(', '),files:{...content.files}};}
const list=(value:string)=>value.split(/[,;]/).map(item=>item.trim()).filter(Boolean);
export function skillsAuthoringContent(form:SkillsAuthoringForm):SkillsAuthoringContent{return{name:form.name.trim(),description:form.description,body:form.body,tags:list(form.tags),required_tools:list(form.requiredTools),files:{...form.files}};}
export function skillsAuthoringValidation(form:SkillsAuthoringForm):string{const content=skillsAuthoringContent(form);return skillDraftValidation({...content,requiredTools:content.required_tools.map(id=>({id,label:id}))});}
export function parseSkillsAuthoringOccurrence(raw:unknown):SkillsAuthoringOccurrence{
 if(!raw||typeof raw!=='object')throw new Error('Invalid skill occurrence.');const value=raw as Record<string,unknown>;
 if(['artifactId','occurrenceId','attemptId'].some(key=>typeof value[key]!=='string'||!value[key])||value.type!=='draft_skill'||!Number.isSafeInteger(value.version)||Number(value.version)<1)throw new Error('Invalid skill occurrence.');
 return{artifactId:String(value.artifactId),version:Number(value.version),type:'draft_skill',occurrenceId:String(value.occurrenceId),attemptId:String(value.attemptId)};
}
export function parseSkillsAuthoringArtifact(raw:unknown,occurrence:SkillsAuthoringOccurrence):SkillsAuthoringArtifact{
 if(!raw||typeof raw!=='object')throw new Error('Invalid skill artifact.');const value=raw as Record<string,unknown>,content=value.content as Record<string,unknown>|null;
 if(value.id!==occurrence.artifactId||value.type!=='draft_skill'||!Number.isSafeInteger(value.version)||Number(value.version)<occurrence.version||!content||['name','description','body'].some(key=>typeof content[key]!=='string')||!Array.isArray(content.tags)||content.tags.some(tag=>typeof tag!=='string')||!Array.isArray(content.required_tools)||content.required_tools.some(tool=>typeof tool!=='string')||!content.files||typeof content.files!=='object'||Array.isArray(content.files)||Object.values(content.files).some(text=>typeof text!=='string')||!value.state||typeof value.state!=='object'||Array.isArray(value.state)||typeof value.persistable!=='boolean'||typeof value.editable!=='boolean')throw new Error('Invalid or mismatched skill artifact.');
 return structuredClone(value) as unknown as SkillsAuthoringArtifact;
}

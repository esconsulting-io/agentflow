import{parseSkillsAuthoringArtifact,parseSkillsAuthoringOccurrence,SkillsArtifactWriteError}from'./skills-authoring.ts';
import type{SkillsAuthoringArtifact,SkillsAuthoringContent,SkillsAuthoringCreated,SkillsAuthoringHost}from'./skills-authoring.ts';
import{skillsContextKey}from'./skills.ts';
import type{WorkspaceContext}from'./workspace-scope.ts';
import{createDemoSkillsRepository}from'./demo-skills-repository.ts';
export function createDemoSkillsAuthoringHost(context:WorkspaceContext,onCreated?:(receipt:SkillsAuthoringCreated,signal:AbortSignal)=>void|Promise<void>):SkillsAuthoringHost{
 const key=skillsContextKey(context),target={provider:context.provider.provider_id,scopeType:context.path?.scope.scope_type??'tenant',scopeId:context.path?.scope.scope_id??''};
 let demoConversation:string|null=null,demoArtifact:Record<string,unknown>|null=null,canCreate=true;
 const repository=createDemoSkillsRepository(context);
 function staticDemo(view:string,body:Record<string,unknown>|undefined,seed:Record<string,unknown>):Record<string,unknown>{
  if(seed.kind!=='skills-authoring-demo-v1')throw new Error('The explicit Skills demo seed is unavailable.');
  const artifact=demoArtifact??=structuredClone(seed.artifact as Record<string,unknown>),occurrence={artifactId:artifact.id,version:artifact.version,type:'draft_skill',occurrenceId:'demo-occurrence-1',attemptId:'demo-attempt-1'};
  if(view==='reset'){demoConversation=`demo-skill-conversation-${crypto.randomUUID()}`;return{conversationId:demoConversation};}
  if(view==='send'){if(body?.conversationId!==demoConversation||!demoConversation)throw new Error('Demo conversation is not current.');return{conversationId:demoConversation,text:seed.text,occurrences:[occurrence]};}
  if(view==='read')return{artifact:structuredClone(artifact)};
  if(view==='save'||view==='marker'){
   if(!body||body.artifactId!==artifact.id||body.expected_version!==artifact.version)throw new SkillsArtifactWriteError('The skill draft changed.','rejected');
   if(view==='save')artifact.content=structuredClone(body.content);else artifact.state={...artifact.state as Record<string,unknown>,...body.state as Record<string,unknown>};artifact.version=Number(artifact.version)+1;return{artifact:structuredClone(artifact)};
  }
  throw new Error('Unsupported explicit demo operation.');
 }
 async function request(view:string,signal:AbortSignal,body?:Record<string,unknown>,query?:Record<string,string>):Promise<Record<string,unknown>>{
  signal.throwIfAborted();const response=await fetch('/demo/skills-authoring.json?'+new URLSearchParams({...target,view,...query}),{method:body?'POST':'GET',headers:body?{'Content-Type':'application/json'}:undefined,body:body?JSON.stringify(body):undefined,signal,cache:'no-store'});
  if([404,405].includes(response.status)&&body){const seed=await fetch('/demo/skills-authoring.json',{signal,cache:'no-store'});if(!seed.ok)throw new Error('Skills demo seed unavailable.');return staticDemo(view,body,await seed.json());}
  if(!response.ok)throw new Error('Skill authoring request unavailable.');const value:unknown=await response.json();signal.throwIfAborted();if(!value||typeof value!=='object'||Array.isArray(value))throw new Error('Invalid skill authoring response.');const record=value as Record<string,unknown>;return record.kind==='skills-authoring-demo-v1'?staticDemo(view,body,record):record;
 }
 async function write(view:'save'|'marker',artifact:SkillsAuthoringArtifact,body:Record<string,unknown>,signal:AbortSignal):Promise<SkillsAuthoringArtifact>{
  let response:Response;try{response=await fetch('/demo/skills-authoring.json?'+new URLSearchParams({...target,view}),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({artifactId:artifact.id,expected_version:artifact.version,...body}),signal});}catch{throw new SkillsArtifactWriteError('Artifact write is not confirmed.','unknown');}
  try{
   let value:Record<string,unknown>;
   if([404,405].includes(response.status)){const seed=await fetch('/demo/skills-authoring.json',{signal,cache:'no-store'});if(!seed.ok)throw new Error('Demo seed unavailable.');value=staticDemo(view,{artifactId:artifact.id,expected_version:artifact.version,...body},await seed.json());}
   else{if(!response.ok)throw new SkillsArtifactWriteError('Unable to save skill draft.',response.status>=500||response.status===408?'unknown':'rejected');const raw=await response.json();value=raw.kind==='skills-authoring-demo-v1'?staticDemo(view,{artifactId:artifact.id,expected_version:artifact.version,...body},raw):raw;}
   return parseSkillsAuthoringArtifact(value.artifact,{artifactId:artifact.id,version:artifact.version,type:'draft_skill',attemptId:'write',occurrenceId:'write'});
  }catch(error){if(error instanceof SkillsArtifactWriteError)throw error;throw new SkillsArtifactWriteError('Artifact response is not confirmed.','unknown');}
 }
 return{key,
  async startNewConversation(signal){const value=await request('reset',signal,{});if(typeof value.conversationId!=='string'||!value.conversationId)throw new Error('New conversation identity unavailable.');return value.conversationId;},
  async send(conversationId,text,signal){const value=await request('send',signal,{conversationId,text});if(value.conversationId!==conversationId||typeof value.text!=='string'||!Array.isArray(value.occurrences))throw new Error('Wrong skill conversation response.');return{conversationId,text:value.text,occurrences:value.occurrences.map(parseSkillsAuthoringOccurrence)};},
  async read(occurrence,signal){const value=await request('read',signal,undefined,{artifactId:occurrence.artifactId,version:String(occurrence.version)});const capability=(value.capabilities as {create?:unknown}|undefined)?.create;if(typeof capability==='boolean')canCreate=capability;return parseSkillsAuthoringArtifact(value.artifact,occurrence);},
  actions:{
   save:(artifact,content,signal)=>write('save',artifact,{content},signal),
   record:(artifact,skillId,signal)=>write('marker',artifact,{state:{created:true,skill_id:skillId}},signal),
   get create(){return canCreate?(content:SkillsAuthoringContent,signal:AbortSignal)=>repository.create(content,signal):undefined;},
   async confirmSkill(id,name,signal){const detail=id?await repository.retrieve(id,signal):await repository.findByName(name,signal),files=Object.fromEntries(await Promise.all(detail.files.map(async file=>[file.path,await repository.content(detail.id,file.path,signal)])));return{detail,files};},
   async returnToSkills(receipt,signal){signal.throwIfAborted();if(!onCreated)throw new Error('Return to Skills is unavailable.');await onCreated(receipt,signal);},
  },
 };
}

import type{Page}from'@playwright/test';
import{installSkillDelete}from'./sp08';
export const skillDesignPrompt='Help me design a new skill. I will describe when it should be used, representative requests, and any important constraints.';
export const skillAuthoringContent={name:'appointment-planning',description:'Plan appointments',body:'# Steps',tags:['scheduling'],required_tools:['schedule_appointment'],files:{} as Record<string,string>};
export async function installSkillAuthoring(page:Page){
 const api=Object.assign(await installSkillDelete(page),{authoringCalls:[]as{view:string;body:Record<string,unknown>|null;url:URL}[],authoringArtifact:{id:'draft-skill-1',version:4,type:'draft_skill',content:structuredClone(skillAuthoringContent),state:{}as Record<string,unknown>,persistable:true,editable:true},createSupported:true,resetErrors:0,artifactReadErrors:0,beforeReset:async()=>{},beforeArtifactRead:async()=>{}});
 await page.route('**/demo/skills-authoring.json*',async route=>{
  const url=new URL(route.request().url()),view=url.searchParams.get('view')??'',body=route.request().method()==='POST'?route.request().postDataJSON()as Record<string,unknown>:null;api.authoringCalls.push({view,body:structuredClone(body),url});
  if(view==='reset'){await api.beforeReset();if(api.resetErrors>0){api.resetErrors--;await route.fulfill({status:503,body:'Reset rejected'});return;}await route.fulfill({json:{conversationId:'conv-skill-1'}});return;}
  if(view==='send'){await route.fulfill({json:{conversationId:'conv-skill-1',text:'Review this skill draft.',occurrences:[{artifactId:api.authoringArtifact.id,version:api.authoringArtifact.version,type:'draft_skill',occurrenceId:'occurrence-1',attemptId:'attempt-1'}]}});return;}
  if(view==='read'){await api.beforeArtifactRead();if(api.artifactReadErrors>0){api.artifactReadErrors--;await route.fulfill({status:503,body:'Artifact unavailable'});return;}await route.fulfill({json:{artifact:structuredClone(api.authoringArtifact),capabilities:{create:api.createSupported}}});return;}
  if(view==='save'||view==='marker'){if(body?.artifactId!==api.authoringArtifact.id||body.expected_version!==api.authoringArtifact.version){await route.fulfill({status:409,body:'Artifact changed'});return;}if(view==='save')api.authoringArtifact.content=structuredClone(body.content)as typeof api.authoringArtifact.content;else api.authoringArtifact.state={...api.authoringArtifact.state,...structuredClone(body.state)as Record<string,unknown>};api.authoringArtifact.version++;await route.fulfill({json:{artifact:structuredClone(api.authoringArtifact)}});return;}
  await route.fulfill({status:400,body:'Unknown authoring fixture operation'});
 });return api;
}

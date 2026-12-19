import type{Page}from'@playwright/test';
import{installSkillAuthoringFiles}from'./sp10';
export type SkillArtifactWrite={view:'save'|'marker';url:URL;body:Record<string,unknown>};
export async function installSkillAuthoringPersistence(page:Page){
 const api=Object.assign(await installSkillAuthoringFiles(page),{artifactWrites:[]as SkillArtifactWrite[],stages:[]as string[],rejectArtifactSaves:0,rejectMarkers:0,loseMarkerResponse:false,beforeArtifactWrite:async(_call:SkillArtifactWrite)=>{},afterArtifactWrite:async(_call:SkillArtifactWrite)=>{}});
 page.on('request',request=>{const view=new URL(request.url()).searchParams.get('view');if(request.method()==='POST'&&view&&['save','create','marker'].includes(view))api.stages.push(view);});
 await page.route('**/demo/skills-authoring.json*',async route=>{
  const url=new URL(route.request().url()),view=url.searchParams.get('view');if(view!=='save'&&view!=='marker'){await route.fallback();return;}
  const body=route.request().postDataJSON()as Record<string,unknown>,call:SkillArtifactWrite={view,url,body:structuredClone(body)};api.artifactWrites.push(call);await api.beforeArtifactWrite(call);
  if(view==='save'&&api.rejectArtifactSaves>0||view==='marker'&&api.rejectMarkers>0){if(view==='save')api.rejectArtifactSaves--;else api.rejectMarkers--;await route.fulfill({status:422,body:'Explicit artifact write rejection'});return;}
  if(body.artifactId!==api.authoringArtifact.id||body.expected_version!==api.authoringArtifact.version){await route.fulfill({status:409,body:'Artifact version changed'});return;}
  if(view==='save')api.authoringArtifact.content=structuredClone(body.content)as typeof api.authoringArtifact.content;else api.authoringArtifact.state={...api.authoringArtifact.state,...structuredClone(body.state)as Record<string,unknown>};api.authoringArtifact.version++;
  await api.afterArtifactWrite(call);if(view==='marker'&&api.loseMarkerResponse){await route.abort('connectionreset');return;}await route.fulfill({json:{artifact:structuredClone(api.authoringArtifact)}});
 });return api;
}

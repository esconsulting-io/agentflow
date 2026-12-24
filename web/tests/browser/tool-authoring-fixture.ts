import {artifactWire,toolWire} from '../fixtures/sdk3-contract.ts';
import {createToolVia} from './tools-creation-actions';
import {readFileSync} from 'node:fs';
import {expect,type Page} from '@playwright/test';
import { parseToolDetail as parseTool } from "../../src/lib/responses/tools.ts";
import { type Artifact } from "../../src/lib/responses/artifacts.ts";
import {installIntegrationTesting} from './integration-testing-fixture';
export {deferred} from './integration-settings-fixture';
const seed=JSON.parse(readFileSync(new URL('../fixtures/tools-workflow-seed.json',import.meta.url),'utf8')).draft;
export function draftArtifact(overrides:Partial<Artifact>={}):Artifact{return artifactWire({id:seed.id,conversation_id:'conversation-authoring',artifact_type:'draft_tool',content:structuredClone(seed.content),state:{},preview:null,created_by_part_id:null,updated_by_part_id:null,created_at:"2026-11-20T00:00:00Z",updated_at:"2026-11-20T00:00:00Z",...overrides}) as unknown as Artifact;}
export const draftPanel=(page:Page)=>page.locator('#tool-draft-panel');
export async function launchAuthoring(page:Page){await page.goto('/configuration/tools');await createToolVia(page,'Create via chat');}
export async function openAuthoringDraft(page:Page){await launchAuthoring(page);await expect(draftPanel(page)).toBeVisible();await expect(draftPanel(page).getByLabel('Name (required)',{exact:true})).toHaveValue('lookup_account');}
export async function validateDraft(page:Page){await draftPanel(page).getByRole('button',{name:'Validate',exact:true}).click();await expect(draftPanel(page).getByRole('status')).toContainText('Structure validated');}
export async function installToolAuthoring(page:Page){
 const integration=await installIntegrationTesting(page),api=integration.settings.api;
 const capabilities={send:true,read:true,updateContent:true,updateState:true,validate:true,register:true};Object.assign(api.host,{authoring:capabilities});
 const artifacts=new Map<string,Artifact>([[seed.id,draftArtifact()]]),messages:{id:string;role:'user'|'assistant';text:string}[]=[];
 const service={integration,api,capabilities,artifacts,messages,refs:[{id:seed.id,type:'draft_tool',title:'lookup_account',complete:true,version:1,persistable:true}] as Record<string,any>[],calls:[] as Record<string,any>[],failure:new Map<string,number>(),before:async(_call:Record<string,any>)=>{},validation:{valid:true,errors:[],execution_tested:false} as Record<string,any>,registerOutcome:'ok' as 'ok'|'no-id'|'disconnect-before'|'disconnect-after',disconnectContent:false,disconnectState:false,failCatalogAfterRegister:false,tools:new Map<string,Record<string,any>>(),
  response(){return{conversation_id:'conversation-authoring',messages:structuredClone(messages),artifacts:structuredClone(this.refs)};},
  sync(){integration.settings.sync();},
 };
 await page.route('**/demo/tools/manage.json*',async route=>{
  const request=route.request(),url=new URL(request.url()),operation=request.method()==='GET'?url.searchParams.get('operation'):request.postDataJSON()?.operation;
  if(!['send-authoring-message','read-authoring-conversation','read-artifact','update-artifact-content','update-artifact-state','validate-authoring-tool','register-tool'].includes(operation??'')){await route.fallback();return;}
  const call=request.method()==='GET'?{operation,artifact_id:url.searchParams.get('artifact_id'),conversation_id:url.searchParams.get('conversation_id')}:request.postDataJSON();service.calls.push(structuredClone(call));await service.before(call);
  const failure=service.failure.get(operation!);if(failure){await route.fulfill({status:failure,json:{message:'Explicit fixture rejection.'}});return;}
  if(operation==='send-authoring-message'){messages.push({id:'user-'+messages.length,role:'user',text:call.intent.text},{id:'assistant-'+messages.length,role:'assistant',text:'Here is a tool draft for review.'});await route.fulfill({json:service.response()});return;}
  if(operation==='read-authoring-conversation'){await route.fulfill({json:service.response()});return;}
  if(operation==='validate-authoring-tool'){await route.fulfill({json:structuredClone(service.validation)});return;}
  if(operation==='register-tool'){
   if(service.registerOutcome==='disconnect-before'){await route.abort('failed');return;}
   const input=call.options,id='registered-'+input.name,tool=parseTool(toolWire({id,name:input.name,description:input.description,function_code:input.function_code,parameters:input.args_schema,tags:input.tags,group:input.group,approval_required:input.approval_required,source:'custom',enabled:true,agents:[],agent_id:null}));service.tools.set(id,structuredClone(tool));
   if(!api.catalogs.tools.some(row=>row.id===id))api.catalogs.tools.push({id,name:input.name,description:input.description,enabled:'Enabled',group:input.group??'',toolInfo:{source:'custom',agentId:null,revision:1,name:input.name,agents:[]}} as any);
   if(service.failCatalogAfterRegister)api.failures.set('tools',503);
   if(service.registerOutcome==='disconnect-after'){await route.abort('failed');return;}await route.fulfill({json:service.registerOutcome==='no-id'?{accepted:true}:tool});return;
  }
  const artifact=artifacts.get(call.artifact_id);if(!artifact){await route.fulfill({status:404,json:{message:'Artifact unavailable.'}});return;}
  if(operation==='update-artifact-content'){artifact.content=structuredClone(call.content);if(service.disconnectContent){service.disconnectContent=false;await route.abort('failed');return;}}
  if(operation==='update-artifact-state'){artifact.state={...artifact.state,...structuredClone(call.state)};if(service.disconnectState){service.disconnectState=false;await route.abort('failed');return;}}
  await route.fulfill({json:structuredClone(artifact)});
 });return service;
}

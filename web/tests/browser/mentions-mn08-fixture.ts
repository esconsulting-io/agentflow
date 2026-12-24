import {expect,type Page} from '@playwright/test';
import {installMentionDeletes} from './mentions-mn07-fixture';
export async function installMentionCreates(page:Page){
 const api=await installMentionDeletes(page);Object.assign(api.data.host,{canCreate:true});
 const createWrites:{operationId:string;context:string;kind:string;input:Record<string,any>}[]=[],checks:{operationId:string;context:string;key:string}[]=[];
 const receipts=new Map<string,string>();
 const creation={before:async()=>{},beforeCheck:async()=>{},rejection:0,outcome:'accepted' as 'accepted'|'unknown-applied'|'unknown-unapplied',receipt:'owned' as 'owned'|'unconfirmed'};
 await page.route('**/demo/mentions-operations?*',async route=>{
  const url=new URL(route.request().url());
  if(route.request().method()==='GET'&&url.searchParams.get('kind')==='create-check'){
   const request={operationId:url.searchParams.get('operationId')!,context:url.searchParams.get('context')!,key:url.searchParams.get('key')!};checks.push({...request});await creation.beforeCheck();const id=receipts.get(request.operationId);await route.fulfill({json:id&&creation.receipt==='owned'?{status:'created',id}:{status:'unconfirmed'}}).catch(()=>{});return;
  }
  const body=route.request().postDataJSON();if(body.kind!=='create'){await route.fallback();return;}
  createWrites.push(structuredClone(body));await creation.before();
  if(creation.rejection){await route.fulfill({status:creation.rejection,json:{outcome:'rejected',message:creation.rejection===409?'Identifier already exists.':`Creation rejected (${creation.rejection}).`}});return;}
  const id=`mt-created-${createWrites.length}`;
  if(creation.outcome!=='unknown-unapplied'){
   const record={id,...structuredClone(body.input),is_system:false,locked:false};api.details[id]=record;api.data.mention_types.push(structuredClone(record));receipts.set(body.operationId,id);
  }
  if(creation.outcome.startsWith('unknown-')){await route.abort('failed');return;}
  await route.fulfill({json:{outcome:'accepted',id}});
 });
 return{...api,creation,createWrites,checks,receipts};
}
export const createPanel=(page:Page)=>page.getByRole('dialog',{name:'New mention',exact:true});
export const newMention=(page:Page)=>page.getByRole('button',{name:'New mention',exact:true});
export async function openCreate(page:Page){await expect(newMention(page)).toBeEnabled();await newMention(page).click();await expect(createPanel(page)).toBeVisible();}
export async function fillCreate(page:Page,name='Escalation',key='escalation'){
 await createPanel(page).getByLabel('Name (required)',{exact:true}).fill(name);await createPanel(page).getByLabel('Identifier (required)',{exact:true}).fill(key);await createPanel(page).getByLabel('Choice 1 name',{exact:true}).fill('Routine');
}
export const createSubmit=(page:Page)=>createPanel(page).getByRole('button',{name:'Create mention',exact:true});

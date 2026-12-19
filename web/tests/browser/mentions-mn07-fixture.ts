import { chooseDrawerAction, drawerActionTrigger, expectDrawerActionEnabled } from './drawer-actions';
import {expect,type Page} from '@playwright/test';
import {installMentionAvailability} from './mentions-mn06-fixture';
import {mentionEditor,editMention} from './mentions-mn03-fixture';
export async function installMentionDeletes(page:Page){
 const api=await installMentionAvailability(page);Object.assign(api.data.host,{canDelete:true});
 const deleteWrites:{id:string;key:string;operationId:string;context:string;kind:string}[]=[];
 const deletion={before:async()=>{},outcome:'accepted' as 'accepted'|'unknown-applied'|'unknown-unapplied',rejection:0,listFailure:0,listMalformed:false,beforeList:async()=>{},listReads:0};
 await page.route('**/*mentions-preview*.json*',async route=>{
  const url=new URL(route.request().url());if(url.searchParams.get('view')!=='mention_types'){await route.fallback();return;}
  api.calls.push({view:'mention_types',context:url.searchParams.get('context'),enabledOnly:url.searchParams.get('enabled_only'),method:'GET'});deletion.listReads++;
  const snapshot=structuredClone(api.data.mention_types),failure=deletion.listFailure,malformed=deletion.listMalformed;
  await deletion.beforeList();await route.fulfill(failure?{status:failure,body:'Inventory unavailable'}:{json:{mention_types:malformed?{invalid:true}:snapshot}}).catch(()=>{});
 });
 await page.route('**/demo/mentions-operations?*',async route=>{
  const body=route.request().postDataJSON();if(body.kind!=='delete'){await route.fallback();return;}
  deleteWrites.push(structuredClone(body));await deletion.before();
  if(deletion.rejection){await route.fulfill({status:deletion.rejection,json:{outcome:'rejected',message:'Deleting this mention was rejected.'}});return;}
  if(deletion.outcome!=='unknown-unapplied'){
   delete api.details[body.id];const index=api.data.mention_types.findIndex(row=>row.id===body.id);if(index>=0)api.data.mention_types.splice(index,1);
  }
  if(deletion.outcome.startsWith('unknown-')){await route.abort('failed');return;}
  await route.fulfill({status:204});
 });
 return{...api,deletion,deleteWrites};
}
export const deleteTrigger=(page:Page)=>drawerActionTrigger(mentionEditor(page));
export const chooseDelete=(page:Page)=>chooseDrawerAction(mentionEditor(page), 'Delete mention');
export const expectDeleteEnabled=(page:Page,enabled:boolean)=>expectDrawerActionEnabled(mentionEditor(page), 'Delete mention', enabled);
export const deleteDialog=(page:Page)=>page.getByRole('alertdialog').filter({has:page.getByRole('heading',{name:/^Delete /})});
export async function openDelete(page:Page,name='Priority'){await editMention(page,name);await chooseDelete(page);await expect(deleteDialog(page)).toBeVisible();}
export async function confirmDelete(page:Page){await deleteDialog(page).getByRole('button',{name:'Delete mention',exact:true}).click();await expect(deleteDialog(page)).toHaveCount(0);}

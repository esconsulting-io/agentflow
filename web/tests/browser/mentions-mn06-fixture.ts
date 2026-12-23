import { availabilityButton } from './availability-actions';
import { expect, type Page } from '@playwright/test';
import { installMentionSearch } from './mentions-mn05-fixture';
import { mentionTable } from './mentions-fixture';
export async function installMentionAvailability(page: Page) {
  const api=await installMentionSearch(page);
  Object.assign(api.data.host,{canSetEnabled:true});
  const availabilityWrites: {id:string;key:string;context:string;operationId:string;enabled:boolean;kind:string}[]=[];
  const availability={before:async(_id:string)=>{},rejection:0,outcome:'accepted' as 'accepted'|'unknown-applied'|'unknown-unapplied'};
  await page.route('**/demo/mentions-operations?*',async route=>{
    const body=route.request().postDataJSON();if(body.kind!=='availability'){await route.fallback();return;}
    availabilityWrites.push(structuredClone(body));await availability.before(body.id);
    if(availability.rejection){await route.fulfill({status:availability.rejection,json:{outcome:'rejected',message:'Availability change was rejected.'}});return;}
    if(availability.outcome!=='unknown-unapplied'){
      api.details[body.id]!.is_enabled=body.enabled;
      api.data.mention_types.find(row=>row.id===body.id)!.is_enabled=body.enabled;
    }
    if(availability.outcome.startsWith('unknown-')){await route.abort('failed');return;}
    await route.fulfill({status:204});
  });
  await page.addInitScript(()=>{(window as any).mentionInvalidations=[];document.addEventListener('mention-consumers-invalidated',event=>(window as any).mentionInvalidations.push(structuredClone((event as CustomEvent).detail)));});
  return {...api,availability,availabilityWrites};
}
export const availabilityRow=(page:Page,name='Priority')=>mentionTable(page).getByRole('row').filter({has:page.getByRole('button',{name:`View ${name} details`,exact:true})});
export const enabledSwitch=(page:Page,name='Priority')=>availabilityButton(availabilityRow(page,name),name);
export const invalidations=(page:Page)=>page.evaluate(()=>(window as any).mentionInvalidations as {contextKey:string;id:string;key:string;reason:string;invalidate:string[]}[]);
export async function switchToBoreal(page:Page){
  const picker=page.getByRole('button',{name:/^Switch scope\. Current:/}).filter({visible:true});await picker.press('Enter');await page.getByRole('combobox',{name:'Product',exact:true}).click();await page.getByRole('option',{name:'Boreal',exact:true}).click();await page.getByRole('button',{name:'Apply context',exact:true}).click();return picker;
}
export async function confirmDiscard(page:Page){await page.getByRole('button',{name:'Discard changes',exact:true}).click();await expect(page.getByRole('alertdialog')).toHaveCount(0);}

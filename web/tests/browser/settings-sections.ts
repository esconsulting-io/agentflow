import {expect,type Locator,type Page} from '@playwright/test';
import type {DisclosureElement} from '@esconsulting-io/acorn-ui-vue';

export async function openSettingsSection(root:Page|Locator,title:string|RegExp){
 const disclosure=typeof title==='string'
  ? root.locator(`acorn-disclosure[label=${JSON.stringify(title)}]`).first()
  : root.getByRole('region',{name:title,exact:true}).locator('acorn-disclosure').first();
 if(!await disclosure.count()){
  await expect(root.getByRole('region',{name:title,exact:true})).toBeVisible();
  return;
 }
 await expect(disclosure).toBeVisible();
 if(!await disclosure.evaluate(element=>(element as DisclosureElement).open))
  await disclosure.locator('summary').filter({visible:true}).click();
 await expect(disclosure).toHaveJSProperty('open',true);
}

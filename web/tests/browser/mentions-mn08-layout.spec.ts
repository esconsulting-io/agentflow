import {test,expect,type Page} from '@playwright/test';
import {mentionDeferred,mentionQuery,mentionTable} from './mentions-fixture';
import {mentionPanel,openMention} from './mentions-mn02-fixture';
import {mentionEditor} from './mentions-mn03-fixture';
import {enabledSwitch,switchToBoreal} from './mentions-mn06-fixture';
import {chooseDelete,confirmDelete} from './mentions-mn07-fixture';
import {closeSearch,runSearch,searchSection} from './mentions-mn05-fixture';
import {installMentionCreates,createPanel,newMention,openCreate,fillCreate,createSubmit} from './mentions-mn08-fixture';
import { clickSettledClose } from './drawer-actions';
const shots=process.env.MENTIONS_SHOTS;
const pageErrors=new WeakMap<Page,string[]>();
test.beforeEach(async({page})=>{const errors:string[]=[];pageErrors.set(page,errors);page.on('pageerror',error=>errors.push(error.message));});
test.afterEach(async({page})=>{expect(pageErrors.get(page)).toEqual([]);});
async function shot(page:import('@playwright/test').Page,name:string){if(shots)await page.screenshot({path:test.info().outputPath(name+'.png'),animations:'disabled'});}

test('MN08 native manual fields and Create footer fit wide narrow short RTL and keyboard',async({page})=>{
 const issues:string[]=[];page.on('pageerror',e=>issues.push(e.message));page.on('console',m=>{if(['warning','error'].includes(m.type()))issues.push(m.text());});
 const api=await installMentionCreates(page);await page.goto('/configuration/mentions');await openCreate(page);await expect(createPanel(page).getByRole('heading',{level:2})).toBeFocused();await page.keyboard.press('Tab');await expect(createPanel(page).getByRole('button',{name:'Close create mention',exact:true})).toBeFocused();await page.keyboard.press('Tab');await expect(createPanel(page).locator('[data-acorn-drawer-body]')).toBeFocused();await page.keyboard.press('Tab');await expect(createPanel(page).getByLabel('Name (required)',{exact:true})).toBeFocused();const name='手動 '+ 'LongUnbroken'.repeat(15);await fillCreate(page,name,'long_manual');
 for(let i=2;i<=10;i++){await createPanel(page).getByRole('button',{name:'Add choice',exact:true}).click();await createPanel(page).getByLabel(`Choice ${i} name`,{exact:true}).fill(`選択 ${i} ${'LongName'.repeat(8)}`);}
 await expect(createPanel(page).locator('form')).toHaveCount(1);await expect(createPanel(page).getByRole('heading',{name:'New mention',exact:true})).toBeVisible();
 for(const[width,height]of [[1600,1000],[390,844],[390,400]]){await page.setViewportSize({width:width!,height:height!});await createPanel(page).getByLabel('Choice 10 name',{exact:true}).scrollIntoViewIfNeeded();await expect(createPanel(page).getByLabel('Choice 10 name',{exact:true})).toBeInViewport();await expect(createSubmit(page)).toBeInViewport();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);await shot(page,`mn08-create-${width}-${height}`);}
 await page.emulateMedia({reducedMotion:'reduce'});await page.evaluate(()=>document.documentElement.dir='rtl');await createSubmit(page).focus();await page.keyboard.press('Enter');await expect(createPanel(page)).toHaveCount(0);await expect(mentionPanel(page).getByRole('heading',{level:2})).toHaveText(name);await expect(mentionPanel(page).getByRole('heading',{level:2})).toBeFocused();await shot(page,'mn08-saved-rtl');expect(api.createWrites).toHaveLength(1);expect(issues).toEqual([]);
});
test('MN08 protects a dirty draft through dismissal, browser Back and unload',async({page})=>{
 const api=await installMentionCreates(page);await page.goto('/configuration/agents');
 const nav=page.getByRole('navigation',{name:'Area pages',exact:true});
 await nav.getByRole('link',{name:'Mentions',exact:true}).click();
 await openCreate(page);await fillCreate(page);
 expect(await page.evaluate(()=>{const event=new Event('beforeunload',{cancelable:true});window.dispatchEvent(event);return event.defaultPrevented;})).toBe(true);
 const dialog=page.getByRole('alertdialog',{name:'Unsaved mention changes',exact:true});
 await expect(nav).toHaveCount(0);await expect(newMention(page)).toHaveCount(0);
 await page.evaluate(()=>history.back());await expect(dialog).toBeVisible();
 await dialog.getByRole('button',{name:'Keep editing',exact:true}).click();
 await expect(createPanel(page).getByLabel('Name (required)',{exact:true})).toHaveValue('Escalation');
 await page.keyboard.press('Escape');
 await dialog.getByRole('button',{name:'Discard changes',exact:true}).click();
 await expect(createPanel(page)).toHaveCount(0);await expect(newMention(page)).toBeFocused();
 await openMention(page);await expect(mentionPanel(page).getByRole('heading',{level:2})).toHaveText('Priority');
 await newMention(page).press('Enter');await fillCreate(page);
 await page.evaluate(()=>history.back());
 await dialog.getByRole('button',{name:'Discard changes',exact:true}).click();
 await expect(page).toHaveURL(/\/configuration\/agents$/);expect(api.createWrites).toHaveLength(0);
});
test('MN08 unknown pending owner blocks navigation close Escape and duplicate creates until receipt recovery',async({page})=>{
 const api=await installMentionCreates(page);api.creation.outcome='unknown-applied';api.creation.receipt='unconfirmed';
 await page.goto('/configuration/agents');const nav=page.getByRole('navigation',{name:'Area pages',exact:true});
 await nav.getByRole('link',{name:'Mentions',exact:true}).click();
 await openCreate(page);await fillCreate(page);await createSubmit(page).click();
 await expect(createPanel(page).getByRole('alert')).toContainText('unconfirmed');
 await expect(createPanel(page).getByRole('button',{name:'Close create mention',exact:true})).toBeDisabled();
 await page.keyboard.press('Escape');await expect(createPanel(page)).toBeVisible();
 await expect(newMention(page)).toHaveCount(0);await expect(nav).toHaveCount(0);
 await page.evaluate(()=>history.back());await expect(page).toHaveURL(/\/configuration\/mentions$/);
 await expect(createPanel(page)).toBeVisible();await expect(createSubmit(page)).toBeDisabled();
 expect(api.createWrites).toHaveLength(1);
 api.creation.receipt='owned';await createPanel(page).getByRole('button',{name:'Check creation',exact:true}).click();
 await expect(mentionPanel(page).getByRole('heading',{level:2})).toHaveText('Escalation');expect(api.createWrites).toHaveLength(1);
});
test('MN08 known-ID recovery rejects wrong or incomplete records and displays independent server normalization',async({page})=>{
 const api=await installMentionCreates(page);await page.goto('/configuration/mentions');await openCreate(page);await fillCreate(page);api.state.readWrongId=true;await createSubmit(page).click();await expect(createPanel(page).getByRole('alert')).toContainText('unconfirmed');api.state.readWrongId=false;api.details['mt-created-1']!.key='other-key';await createPanel(page).getByRole('button',{name:'Check creation',exact:true}).click();await expect(createPanel(page)).toBeVisible();api.details['mt-created-1']!.key='escalation';delete api.details['mt-created-1']!.source_config;await createPanel(page).getByRole('button',{name:'Check creation',exact:true}).click();await expect(createPanel(page)).toBeVisible();api.details['mt-created-1']!.source_config=structuredClone(api.createWrites[0]!.input.source_config);api.details['mt-created-1']!.label='Server normalized name';await createPanel(page).getByRole('button',{name:'Check creation',exact:true}).click();await expect(mentionPanel(page).getByRole('heading',{level:2})).toHaveText('Server normalized name');expect(api.createWrites).toHaveLength(1);
});
test('MN08 unknown unapplied receipt never permits a retry from an empty or same-key inventory',async({page})=>{
 const api=await installMentionCreates(page);api.creation.outcome='unknown-unapplied';await page.goto('/configuration/mentions');await openCreate(page);await fillCreate(page);await createSubmit(page).click();await expect(createPanel(page).getByRole('alert')).toContainText('unconfirmed');await createPanel(page).getByRole('button',{name:'Check creation',exact:true}).click();await expect(createSubmit(page)).toBeDisabled();api.details['other-actor']={...structuredClone(api.details['mt-priority-A']!),id:'other-actor',key:'escalation',label:'Other actor'};api.data.mention_types.push(api.details['other-actor'] as any);await createPanel(page).getByRole('button',{name:'Check creation',exact:true}).click();await expect(createPanel(page)).toBeVisible();await expect(createSubmit(page)).toBeDisabled();expect(api.calls.filter(c=>c.view==='detail')).toHaveLength(0);expect(api.createWrites).toHaveLength(1);
});
test('MN08 shipped manual creation joins saved search edit availability and delete without an operations service',async({page})=>{
 const api=await installMentionCreates(page);await page.unroute('**/*mentions-preview*.json*');await page.goto('/configuration/mentions');await openCreate(page);await fillCreate(page,'Local manual','local_manual');await createSubmit(page).click();await expect(mentionPanel(page).getByRole('heading',{level:2})).toHaveText('Local manual');await runSearch(page,'Routine');await expect(searchSection(page).getByRole('listitem')).toHaveCount(1);await closeSearch(page);await mentionPanel(page).getByRole('button',{name:'Edit',exact:true}).click();await expect(mentionEditor(page).getByLabel('Identifier',{exact:true})).toBeDisabled();await mentionEditor(page).getByLabel('Description',{exact:true}).fill('Saved after creation');await mentionEditor(page).getByRole('button',{name:'Save',exact:true}).click();await expect(mentionPanel(page)).toContainText('Saved after creation');await enabledSwitch(page,'Local manual').press('Space');await expect(enabledSwitch(page,'Local manual')).toBeEnabled();await expect(enabledSwitch(page,'Local manual')).not.toBeChecked();await mentionPanel(page).getByRole('button',{name:'Edit',exact:true}).click();await chooseDelete(page);await confirmDelete(page);await expect(mentionPanel(page)).toHaveCount(0);await expect(page.getByRole('button',{name:'View Local manual details',exact:true})).toHaveCount(0);expect(api.createWrites).toHaveLength(0);expect(api.writes).toHaveLength(0);expect(api.availabilityWrites).toHaveLength(0);expect(api.deleteWrites).toHaveLength(0);
});
test('MN08 invalid local inputs and server permission failures retain the manual draft without phantom rows',async({page})=>{
 const api=await installMentionCreates(page);await page.goto('/configuration/mentions');await openCreate(page);await fillCreate(page,'Escalation','Bad-Key');await expect(createSubmit(page)).toBeDisabled();await expect(createPanel(page).getByLabel('Identifier (required)',{exact:true})).toHaveAttribute('aria-invalid','true');expect(api.createWrites).toHaveLength(0);await createPanel(page).getByLabel('Identifier (required)',{exact:true}).fill('escalation');api.creation.rejection=403;await createSubmit(page).click();await expect(createPanel(page).getByRole('alert')).toContainText('403');api.creation.rejection=503;await createSubmit(page).click();await expect(createPanel(page).getByRole('alert')).toContainText('503');await expect(createPanel(page).getByLabel('Choice 1 name',{exact:true})).toHaveValue('Routine');expect(api.data.mention_types.filter(r=>r.key==='escalation')).toHaveLength(0);api.creation.rejection=0;await createSubmit(page).click();await expect(mentionPanel(page).getByRole('heading',{level:2})).toHaveText('Escalation');expect(api.createWrites).toHaveLength(3);
});
test('MN08 preserves a kept draft and starts clean when creation moves to another scope',async({page})=>{
 const api=await installMentionCreates(page);await page.goto('/configuration/mentions');await openCreate(page);await fillCreate(page);
 const scope=page.getByRole('button',{name:/^Switch scope\. Current:/}).filter({visible:true});
 await expect(scope).toHaveCount(0);
 const close=createPanel(page).getByRole('button',{name:'Close create mention',exact:true});
 await clickSettledClose(close);
 const dialog=page.getByRole('alertdialog',{name:'Unsaved mention changes',exact:true});
 await dialog.getByRole('button',{name:'Keep editing',exact:true}).click();
 await expect(createPanel(page).getByLabel('Name (required)',{exact:true})).toHaveValue('Escalation');
 await expect(close).toBeFocused();
 await clickSettledClose(close);await dialog.getByRole('button',{name:'Discard changes',exact:true}).click();
 await expect(createPanel(page)).toHaveCount(0);
 await switchToBoreal(page);await openCreate(page);
 await expect(createPanel(page).getByLabel('Name (required)',{exact:true})).toHaveValue('');
 await expect(createPanel(page).getByRole('combobox',{name:/Data source|Data object|Mapping/})).toHaveCount(0);
 await expect(createPanel(page).getByRole('button',{name:/Data source|Data object/})).toHaveCount(0);
 expect(api.createWrites).toHaveLength(0);expect(api.calls.filter(call=>call.view==='host').at(-1)!.context).toContain('boreal');
});

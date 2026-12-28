import { openSkillFileChooser } from './upload-dialogs';
import { expect,test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { installSkillEditor } from '../fixtures/skills/sp04';
import { skillPackage } from '../fixtures/skills/sp03';
import { clickSettledClose } from './drawer-actions';
const saved=(page:Page)=>page.locator('acorn-panel[label="Skill details"]');
const editor=(page:Page)=>page.locator('acorn-panel[label="Skill editor"]');
const imported=(page:Page)=>page.getByRole('dialog',{name:'New skill',exact:true});
async function discardChanges(page:Page){await page.getByRole('alertdialog',{name:'Unsaved skill changes',exact:true}).getByRole('button',{name:'Discard changes',exact:true}).click();}
async function openSaved(page:Page){await page.goto('/configuration/skills');await page.getByRole('button',{name:'Open appointment-scheduling',exact:true}).click();await expect(saved(page)).toContainText('Saved appointment guidance.');}
async function edit(page:Page){await openSaved(page);await saved(page).getByRole('button',{name:'Edit',exact:true}).click();await expect(editor(page).getByRole('textbox',{name:'Description',exact:true})).toBeVisible();}
async function create(page:Page){await page.goto('/configuration/skills');await page.getByRole('button',{name:'Create',exact:true}).click();const chooser=await openSkillFileChooser(page);await chooser.setFiles(skillPackage);await expect(imported(page).getByRole('textbox',{name:'Name (required)',exact:true})).toBeVisible();}

test('local/skill.editor.open',async({page})=>{
 const api=await installSkillEditor(page);let release!:()=>void;const gate=new Promise<void>(resolve=>{release=resolve;});api.beforeFile=()=>gate;
 await openSaved(page);const button=saved(page).getByRole('button',{name:'Edit',exact:true});await button.click();
 await expect(button).toBeDisabled();await expect.poll(()=>api.fileReads.length).toBe(2);await expect(editor(page)).toHaveCount(0);
 release();await expect(editor(page).getByRole('heading',{name:'Edit appointment-scheduling',exact:true})).toBeVisible();
 await expect(editor(page).getByRole('textbox',{name:'Name (required)',exact:true})).toHaveCount(0);
 expect(api.fileReads.sort()).toEqual(['skill-A:references/guide.md','skill-A:scripts/check.py']);expect(api.creates).toEqual([]);
});

test('local/skill.editor.prepare-error',async({page})=>{
 const api=await installSkillEditor(page);api.fileErrors.add('skill-A:scripts/check.py');await openSaved(page);await saved(page).getByRole('button',{name:'Edit',exact:true}).click();
 await expect(saved(page).getByRole('alert')).toContainText('Unable to edit skill');await expect(editor(page)).toHaveCount(0);await expect(saved(page)).toContainText('Saved appointment guidance.');expect(api.creates).toEqual([]);
});

test('local/skill.editor.name',async({page})=>{
 const api=await installSkillEditor(page);await create(page);const name=imported(page).getByRole('textbox',{name:'Name (required)',exact:true}),save=imported(page).getByRole('button',{name:'Save',exact:true});
 for(const invalid of ['','Appointment','two--hyphens','-leading','trailing-','with space']){await name.fill(invalid);await expect(save).toBeDisabled();}
 await name.fill('  valid-2  ');await expect(save).toBeEnabled();expect(api.creates).toEqual([]);
});

test('local/skill.editor.description',async({page})=>{
 const api=await installSkillEditor(page);await edit(page);const description=editor(page).getByRole('textbox',{name:'Description',exact:true});await description.fill('');await expect(description).toHaveValue('');await description.pressSequentially('Exact local description');await expect(description).toHaveValue('Exact local description');await expect(description).toBeFocused();expect(api.details.get('skill-A')!.description).toBe('Saved appointment guidance.');expect(api.creates).toEqual([]);
});

test('local/skill.editor.tags',async({page})=>{
 const api=await installSkillEditor(page);await edit(page);const tags=editor(page).getByRole('textbox',{name:'Tag name',exact:true});
 await tags.fill('first');await tags.press('Enter');
 await expect(editor(page).getByRole('button',{name:'Remove tag first',exact:true})).toBeVisible();
 await editor(page).getByRole('button',{name:'Remove tag scheduling',exact:true}).click();
 await expect(tags).toBeFocused();expect(api.details.get('skill-A')!.tags).toEqual(['scheduling']);expect(api.creates).toEqual([]);
});

test('local/skill.editor.playbook',async({page})=>{
 const api=await installSkillEditor(page);await edit(page);await editor(page).getByRole('tab',{name:/^Files/}).click();const body=editor(page).getByRole('textbox',{name:'Playbook',exact:true});await body.fill('# Local\n"quotes" and \\slashes');await expect(body).toHaveValue('# Local\n"quotes" and \\slashes');await body.fill('');await expect(body).toHaveValue('');expect(api.details.get('skill-A')!.body).toBe('# Appointment playbook\nUse the scheduling tool.');expect(api.creates).toEqual([]);
});

test('local/skill.editor.cancel-edit', async ({ page }) => {
  const api = await installSkillEditor(page);
  await page.setViewportSize({ width: 1440, height: 900 });
  await edit(page);
  const overview = saved(page).getByRole('tab', { name: 'Overview', exact: true });
  await editor(page).getByRole('button', { name: 'Done editing', exact: true }).click();
  await expect(overview).toHaveAttribute('aria-selected', 'true');

  await saved(page).getByRole('button', { name: 'Edit', exact: true }).click();
  await editor(page).getByRole('textbox', { name: 'Description', exact: true }).fill('Discard me');
  await clickSettledClose(editor(page).getByRole('button', { name: 'Close skill editor', exact: true }));
  await discardChanges(page);
  await expect(saved(page)).toContainText('Saved appointment guidance.');
  await expect(editor(page)).toHaveCount(0);
  await expect(overview).toHaveAttribute('aria-selected', 'true');
  expect(api.creates).toEqual([]);
});

test('local/skill.editor.cancel-create',async({page})=>{
 const api=await installSkillEditor(page);await create(page);await imported(page).getByRole('textbox',{name:'Description',exact:true}).fill('Discard me');await clickSettledClose(imported(page).getByRole('button',{name:'Close import',exact:true}));await discardChanges(page);await expect(imported(page)).toHaveCount(0);await expect(page.getByRole('button',{name:'Create',exact:true})).toBeFocused();expect(api.creates).toEqual([]);
});

test('local/skill.editor.dirty-footer',async({page})=>{
 const api=await installSkillEditor(page);await edit(page);const description=editor(page).getByRole('textbox',{name:'Description',exact:true}),save=editor(page).getByRole('button',{name:'Save changes',exact:true}),clear=editor(page).getByRole('button',{name:'Clear changes',exact:true});
 await expect(save).toHaveCount(0);await expect(clear).toHaveCount(0);await description.fill('Changed');await expect(save).toBeVisible();await expect(editor(page)).toContainText('There are unsaved changes');await description.fill('Saved appointment guidance.');await expect(save).toHaveCount(0);await description.fill('Changed again');await clear.click();await expect(description).toHaveValue('Saved appointment guidance.');await expect(save).toHaveCount(0);await expect(editor(page).getByRole('heading',{name:'Edit appointment-scheduling',exact:true})).toBeFocused();expect(api.creates).toEqual([]);
});

test('SP04 preserves focus, native footer and readable fields across wide, narrow and RTL layouts',async({page}, info)=>{
 const api=await installSkillEditor(page);await page.setViewportSize({width:1440,height:1000});await edit(page);
 const title=editor(page).getByRole('heading',{name:'Edit appointment-scheduling',exact:true}),description=editor(page).getByRole('textbox',{name:'Description',exact:true});
 await expect(title).toBeFocused();await description.fill('Local appointment guidance across offices, teams and time zones.');await expect(editor(page).getByRole('button',{name:'Save changes',exact:true})).toBeVisible();await expect(page.locator('[data-split-panel-motion]')).toHaveCount(0);await page.screenshot({path:info.outputPath('skills-sp04-wide.png')});
 await page.setViewportSize({width:390,height:844});await expect(page.getByRole('table',{name:'Skills',exact:true})).toBeHidden();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);await page.screenshot({path:info.outputPath('skills-sp04-narrow.png')});
 await editor(page).getByRole('button',{name:'Clear changes',exact:true}).click();await expect(title).toBeFocused();await expect(description).toHaveValue('Saved appointment guidance.');
 await page.emulateMedia({reducedMotion:'reduce'});await page.evaluate(()=>document.documentElement.dir='rtl');await description.fill('RTL local work');await editor(page).getByRole('tab',{name:/^Files/}).click();
 await editor(page).getByRole('treeitem',{name:'SKILL.md',exact:true}).click();
 expect(await editor(page).getByRole('textbox',{name:'Playbook',exact:true}).evaluate(control=>getComputedStyle(control).direction)).toBe('ltr');await page.screenshot({path:info.outputPath('skills-sp04-rtl.png')});
 await clickSettledClose(editor(page).getByRole('button',{name:'Close skill editor',exact:true}));await discardChanges(page);await expect(saved(page)).toContainText('Saved appointment guidance.');await expect(saved(page).getByRole('heading',{name:'appointment-scheduling',exact:true})).toBeFocused();
 await clickSettledClose(saved(page).getByRole('button',{name:'Close skill details',exact:true}));await expect(page.getByRole('button',{name:'Open appointment-scheduling',exact:true})).toBeFocused();expect(api.creates).toEqual([]);
});

test('SP04 keeps System and explicitly noneditable records read-only',async({page})=>{
 const api=await installSkillEditor(page);Object.assign(api.details.get('skill-B')!,{editable:false});await page.goto('/configuration/skills');
 for(const name of ['meeting-notes','system-planning']){await page.getByRole('button',{name:`Open ${name}`,exact:true}).press('Enter');await expect(saved(page).getByRole('heading',{name,exact:true})).toBeVisible();await expect(saved(page).getByRole('button',{name:'Edit',exact:true})).toHaveCount(0);}
 expect(api.creates).toEqual([]);
});

test('SP04 ignores late preparation after another record is selected',async({page})=>{
 const api=await installSkillEditor(page);let release!:()=>void;const gate=new Promise<void>(resolve=>{release=resolve;});api.beforeFile=()=>gate;
 await page.setViewportSize({width:1440,height:1000});await openSaved(page);await saved(page).getByRole('button',{name:'Edit',exact:true}).click();await expect.poll(()=>api.fileReads.length).toBe(2);
 await page.getByRole('button',{name:'Open system-planning',exact:true}).press('Enter');await expect(saved(page).getByRole('heading',{name:'system-planning',exact:true})).toBeVisible();release();await expect.poll(()=>api.fileCompleted.length).toBe(2);await expect(editor(page)).toHaveCount(0);await expect(saved(page).getByRole('heading',{name:'system-planning',exact:true})).toBeVisible();expect(api.creates).toEqual([]);
});

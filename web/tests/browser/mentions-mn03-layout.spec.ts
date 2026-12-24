import { expect, test } from '@playwright/test';
import { mkdir } from 'node:fs/promises';
import { installMentionEditor, editMention, mentionEditor as editor } from './mentions-mn03-fixture';
import { mentionPanel, openMention } from './mentions-mn02-fixture';
import { mentionQuery } from './mentions-fixture';
import { clickSettledClose } from './drawer-actions';
const shots = process.env.MENTIONS_SHOTS;
test('MN03 native editor layout, keyboard, RTL and reduced motion retain a local draft', async ({ page }) => {
  const issues: string[] = [];
  page.on('pageerror', error => issues.push(error.message));
  page.on('console', message => { if (message.type() === 'warning' || message.type() === 'error') issues.push(message.text()); });
  const api = await installMentionEditor(page); await page.setViewportSize({width:1600,height:1000}); await page.goto('/configuration/mentions');
  await mentionQuery(page).fill('prior'); await openMention(page);
  const edit = mentionPanel(page).getByRole('button',{name:'Edit',exact:true}); await edit.focus(); await edit.press('Enter');
  await expect(editor(page).getByRole('heading',{name:'Edit Priority',exact:true})).toBeFocused();
  expect(await editor(page).locator('form').count()).toBe(1); expect(await page.locator('form form').count()).toBe(0);
  await page.keyboard.press('Tab'); await expect(editor(page).getByRole('button',{name:'Close mention editor',exact:true})).toBeFocused(); await page.keyboard.press('Tab'); await expect(editor(page).getByRole('region',{name:'Form content',exact:true})).toBeFocused(); await page.keyboard.press('Tab'); await expect(editor(page).getByLabel('Name (required)',{exact:true})).toBeFocused();
  await editor(page).getByLabel('Name (required)',{exact:true}).fill('優先度 '+ 'Unbroken'.repeat(35));
  const trigger=editor(page).getByRole('combobox',{name:'Trigger (required)',exact:true}); await trigger.focus(); await trigger.press('Enter'); await expect(page.getByRole('option',{name:'#',exact:true})).toBeVisible(); await page.keyboard.press('Escape'); await expect(trigger).toBeFocused();
  const nothing=editor(page).getByRole('radio',{name:'Nothing',exact:true}); await nothing.focus(); await nothing.press('ArrowDown');
  await expect(editor(page).getByRole('radio',{name:'Open a link',exact:true})).toBeChecked(); await expect(editor(page).getByLabel('Link (required)',{exact:true})).toBeVisible();
  await editor(page).getByLabel('Link (required)',{exact:true}).fill('/cases/{id}');
  for (const [width,height] of [[1600,1000],[390,844],[390,400]]) {
    await page.setViewportSize({width:width!,height:height!});
    await editor(page).getByRole('button',{name:'Save',exact:true}).scrollIntoViewIfNeeded(); await expect(editor(page).getByRole('button',{name:'Clear',exact:true})).toBeInViewport();
    await expect(editor(page).getByLabel('Link (required)',{exact:true})).toHaveValue('/cases/{id}');
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    await editor(page).getByLabel('Choice 3 secondary text',{exact:true}).scrollIntoViewIfNeeded(); await expect(editor(page).getByLabel('Choice 3 secondary text',{exact:true})).toBeInViewport();
    await editor(page).getByLabel('Name (required)',{exact:true}).scrollIntoViewIfNeeded();
    if(shots){await mkdir(shots,{recursive:true});await page.screenshot({path:`${shots}/mn03-${width}-${height}.png`,animations:'disabled'});}
  }
  await page.setViewportSize({width:390,height:844}); await page.emulateMedia({reducedMotion:'reduce'}); await page.evaluate(()=>document.documentElement.dir='rtl');
  await editor(page).getByRole('button',{name:'Move choice 2 up',exact:true}).click(); await expect(editor(page).getByLabel('Choice 1 name',{exact:true})).toHaveValue('High');
  await editor(page).getByRole('button',{name:'Clear',exact:true}).click(); await expect(editor(page).getByRole('heading',{name:'Edit Priority',exact:true})).toBeFocused();
  await expect(editor(page).getByLabel('Name (required)',{exact:true})).toHaveValue('Priority');
  if(shots)await page.screenshot({path:`${shots}/mn03-rtl.png`,animations:'disabled'});
  await clickSettledClose(editor(page).getByRole('button',{name:'Close mention editor',exact:true})); await expect(mentionPanel(page).getByRole('button',{name:'Edit',exact:true})).toBeFocused();
  await clickSettledClose(mentionPanel(page).getByRole('button',{name:'Close mention details',exact:true})); await expect(mentionQuery(page)).toHaveValue('prior');
  expect(api.calls.every(c=>c.method==='GET')).toBe(true); expect(issues).toEqual([]);
});
test('MN03 entry permission, saved lock and omitted source config gates remain honest', async ({ page }) => {
  const api=await installMentionEditor(page); await page.goto('/configuration/mentions'); await openMention(page,'Account'); await expect(mentionPanel(page).getByRole('button',{name:'Edit',exact:true})).toHaveCount(0);
  for(const permission of [false,null]) {
    Object.assign(api.data.host,{canManageTenant:permission}); await page.reload(); await openMention(page); await expect(mentionPanel(page).getByRole('button',{name:'Edit',exact:true})).toHaveCount(0);
  }
  Object.assign(api.data.host,{canManageTenant:true}); delete api.details['mt-priority-A']!.source_config; await page.reload(); await openMention(page);
  const edit=mentionPanel(page).getByRole('button',{name:'Edit',exact:true}); await expect(edit).toBeDisabled(); await edit.focus();
  await expect(page.getByRole('tooltip').filter({hasText:'The complete saved configuration is unavailable. Reload details before editing.'})).toBeVisible(); await edit.press('Enter'); await expect(editor(page)).toHaveCount(0);
});
test('MN03 local editor follows exact saved identity and never retargets a draft', async ({ page }) => {
  const api=await installMentionEditor(page); await page.setViewportSize({width:1600,height:1000}); await page.goto('/configuration/mentions'); await editMention(page); await editor(page).getByLabel('Name (required)',{exact:true}).fill('Draft A');
  await openMention(page,'Support case'); await page.getByRole('alertdialog',{name:'Unsaved mention changes',exact:true}).getByRole('button',{name:'Discard changes',exact:true}).click(); await expect(editor(page)).toHaveCount(0); await expect(mentionPanel(page)).toContainText('Saved definition for Support case.');
  await mentionPanel(page).getByRole('button',{name:'Edit',exact:true}).click(); await expect(editor(page).getByLabel('Name (required)',{exact:true})).toHaveValue('Support case'); await expect(editor(page).getByLabel('Choice 1 name',{exact:true})).toHaveCount(0);
  await clickSettledClose(editor(page).getByRole('button',{name:'Close mention editor',exact:true})); await openMention(page); await mentionPanel(page).getByRole('button',{name:'Edit',exact:true}).click(); await expect(editor(page).getByLabel('Name (required)',{exact:true})).toHaveValue('Priority');
  expect(api.details['mt-priority-A']!.label).toBe('Priority'); expect(api.calls.every(c=>c.method==='GET')).toBe(true);
});
test('MN03 saved long label and blank static options remain usable at 390px', async ({ page }) => {
  const api=await installMentionEditor(page), label='長い名称'+'VeryLongUnbroken'.repeat(18); api.data.mention_types[0]!.label=label; api.details['mt-priority-A']!.label=label; api.details['mt-priority-A']!.source_config={options:[]};
  await page.setViewportSize({width:390,height:844}); await page.goto('/configuration/mentions'); await editMention(page,label);
  await expect(editor(page).getByRole('heading',{name:`Edit ${label}`,exact:true})).toBeVisible(); await expect(editor(page).getByLabel('Choice 1 name',{exact:true})).toHaveValue('');
  await editor(page).getByLabel('Choice 1 name',{exact:true}).scrollIntoViewIfNeeded(); await expect(editor(page).getByRole('button',{name:'Remove choice 1',exact:true})).toBeDisabled();
  await expect(editor(page).getByText('Enter at least one valid choice.',{exact:true})).toBeVisible();
  await editor(page).getByLabel('Choice 1 name',{exact:true}).fill('First'); await expect(editor(page).getByRole('button',{name:'Save',exact:true})).toBeDisabled();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  if(shots){await mkdir(shots,{recursive:true});await page.screenshot({path:`${shots}/mn03-long.png`,animations:'disabled'});}
});

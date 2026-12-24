import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { installSkillImport, skillPackage } from '../fixtures/skills/sp03';
import { openSkillFileChooser, openSkillUpload, skillUploadDialog } from './upload-dialogs';
import { clickSettledClose } from './drawer-actions';
const panel = (page:Page) => page.getByRole('dialog',{name:'New skill',exact:true});
async function choose(page:Page, drawerOpen = false) {
  const create = page.getByRole('button',{name:'Create',exact:true});
  if (drawerOpen) await create.press('Enter');
  else await create.click();
  return openSkillFileChooser(page);
}

test('local/skill.import.choose', async ({page}) => {
  const api=await installSkillImport(page);await page.goto('/configuration/skills');
  const chooser=await choose(page);expect(chooser.isMultiple()).toBe(true);
  expect(await chooser.element().getAttribute('accept')).toBe('.md,.txt,.json,.yaml,.yml');
  expect(api.previews).toEqual([]);expect(api.creates).toEqual([]);
});

test('local/skill.import.cancel', async ({page}) => {
  const api=await installSkillImport(page);await page.goto('/configuration/skills');
  await page.getByRole('button',{name:'Open meeting-notes',exact:true}).click();
  await expect(page.locator('acorn-panel[label="Skill details"]')).toContainText('Summarize meetings');
  const chooser=await choose(page, true);await chooser.setFiles([]);
  await expect(skillUploadDialog(page)).toBeVisible();
  await expect(skillUploadDialog(page).getByRole('button', { name: 'Close upload dialog', exact: true })).toBeVisible();
  await expect(skillUploadDialog(page).getByRole('button', { name: 'Close dialog', exact: true })).toHaveCount(0);
  await page.keyboard.press('Escape');
  await expect(skillUploadDialog(page)).toBeHidden();
  await expect(page.getByRole('button',{name:'Create',exact:true})).toBeFocused();
  await expect(page.locator('acorn-panel[label="Skill details"]')).toContainText('Summarize meetings');
  await expect(panel(page)).toHaveCount(0);expect(api.previews).toEqual([]);expect(api.creates).toEqual([]);
});

test('local/skill.package.import', async ({page}) => {
  const api=await installSkillImport(page);await page.goto('/configuration/skills');
  await page.getByRole('button',{name:'Create',exact:true}).click();
  const dialog = await openSkillUpload(page);
  await dialog.locator('acorn-file-upload').evaluate((area, files) => {
    const transfer = new DataTransfer();
    for (const file of files) transfer.items.add(new File([file.content], file.name, { type: file.type }));
    area.dispatchEvent(new DragEvent('drop', { bubbles: true, dataTransfer: transfer }));
  }, skillPackage.map(file => ({ name: file.name, content: file.buffer.toString(), type: file.mimeType })));
  await expect(dialog).toBeHidden();
  await expect(panel(page).getByRole('textbox',{name:'Name (required)',exact:true})).toHaveValue('appointment-planning');
  await expect(panel(page).getByRole('textbox',{name:'Description',exact:true})).toHaveValue('Plan appointments');
  await expect(panel(page).getByRole('textbox',{name:'Playbook',exact:true})).toHaveValue('# Steps');
  await expect(panel(page).getByRole('textbox',{name:'Tags',exact:true})).toHaveValue('scheduling');
  await expect(panel(page)).toContainText('references/guide.md');
  expect(api.previews.map(p=>p.files)).toEqual([{'SKILL.md':skillPackage[0]!.buffer.toString(),'guide.md':'# Guide'}]);
  expect(api.creates).toEqual([]);
});

test('local/skill.import.pending', async ({page}) => {
  const api=await installSkillImport(page);let release!:()=>void;
  api.beforePreview=()=>new Promise<void>(resolve=>{release=resolve;});
  await page.goto('/configuration/skills');const chooser=await choose(page);await chooser.setFiles(skillPackage);
  await expect.poll(()=>api.previews.length).toBe(1);
  await expect(page.getByRole('button',{name:'Create',exact:true})).toBeDisabled();
  await expect(skillUploadDialog(page)).toBeHidden();
  expect(api.previews).toHaveLength(1);release();
  await expect(panel(page).getByRole('textbox',{name:'Name (required)',exact:true})).toHaveValue('appointment-planning');expect(api.previews).toHaveLength(1);
});

test('local/skill.import.error', async ({page}) => {
  const api=await installSkillImport(page);api.failPreview=true;
  await page.goto('/configuration/skills');const chooser=await choose(page);await chooser.setFiles(skillPackage);
  await expect(page.getByRole('alert')).toContainText('Unable to import skill');
  await expect(page.locator('input[type="file"]')).toHaveValue('');
  await page.getByRole('button',{name:'Dismiss import error',exact:true}).click();
  await expect(page.getByRole('alert')).toHaveCount(0);api.failPreview=false;
  const retry=await choose(page);await retry.setFiles(skillPackage);
  await expect(panel(page).getByRole('textbox',{name:'Name (required)',exact:true})).toHaveValue('appointment-planning');expect(api.previews).toHaveLength(2);expect(api.creates).toEqual([]);
});

test('local/skill.import.duplicate-path', async ({page}) => {
  const api=await installSkillImport(page);await page.goto('/configuration/skills');
  const chooser=await choose(page);await chooser.setFiles([
    {name:'guide.md',mimeType:'text/plain',buffer:Buffer.from('first')},
    {name:'guide.md',mimeType:'text/plain',buffer:Buffer.from('second')},
  ]);
  await expect(page.getByRole('alert')).toContainText('Duplicate file path: guide.md');
  expect(api.previews).toEqual([]);expect(api.creates).toEqual([]);
  await expect(page.locator('input[type="file"]')).toHaveValue('');
});

test('local/skill.import.required-tools', async ({page}) => {
  const api=await installSkillImport(page);await page.goto('/configuration/skills');
  const chooser=await choose(page);await chooser.setFiles(skillPackage);
  await expect(panel(page).getByRole('region',{name:'Required tools',exact:true})).toContainText('schedule_appointment');
  await expect(panel(page).getByRole('textbox',{name:/tool/i})).toHaveCount(0);
  expect(api.creates).toEqual([]);
});

test('SP03 review uses the root companion, scrolls long content and returns focus on Escape', async ({page}) => {
  const api=await installSkillImport(page);
  api.preview.description='Review imported appointment guidance across offices, teams and time zones.';
  api.preview.files=Object.fromEntries(Array.from({length:24},(_,index)=>[`references/guide-${index}.md`,'# Guide'])) as typeof api.preview.files;
  await page.setViewportSize({width:1440,height:1000});await page.goto('/configuration/skills');
  const chooser=await choose(page);await chooser.setFiles(skillPackage);
  await expect(panel(page).getByRole('heading',{name:'New skill',exact:true})).toBeFocused();
  await expect(page.locator('[data-split-panel-motion]')).toHaveCount(0);
  await page.screenshot({path:`${process.env.SKILLS_CAPTURE_DIR??'/tmp'}/skills-sp03-wide.png`});
  await page.setViewportSize({width:390,height:844});
  await expect(page.getByRole('table',{name:'Skills',exact:true})).toBeHidden();
  const lastFile=panel(page).getByRole('treeitem',{name:'guide-23.md',exact:true});await lastFile.scrollIntoViewIfNeeded();await lastFile.click();
  await expect(panel(page).getByRole('textbox',{name:'Contents of references/guide-23.md',exact:true})).toHaveValue('# Guide');
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  await page.screenshot({path:`${process.env.SKILLS_CAPTURE_DIR??'/tmp'}/skills-sp03-narrow.png`});
  await page.keyboard.press('Escape');
  await expect(panel(page)).toHaveCount(0);
  await expect(page.getByRole('button',{name:'Create',exact:true})).toBeFocused();
  await page.emulateMedia({reducedMotion:'reduce'});await page.evaluate(()=>document.documentElement.dir='rtl');
  const rtl=await choose(page);await rtl.setFiles(skillPackage);
  await expect(panel(page).getByRole('heading',{name:'New skill',exact:true})).toBeFocused();
  await expect(page.locator('[data-split-panel-motion]')).toHaveCount(0);
  await page.screenshot({path:`${process.env.SKILLS_CAPTURE_DIR??'/tmp'}/skills-sp03-rtl.png`});
  await page.keyboard.press('Escape');await expect(page.getByRole('button',{name:'Create',exact:true})).toBeFocused();
  expect(api.creates).toEqual([]);
});

test('SP03 static demo can review a package without a connected preview service', async ({page}) => {
  await page.route('**/api/runtime-config',async route=>{
    const response=await route.fetch(),config=await response.json();
    await route.fulfill({json:{...config,mode:'preview',agentflow:{...config.agentflow,enabled:false}}});
  });
  await page.goto('/configuration/skills');const chooser=await choose(page);await chooser.setFiles(skillPackage);
  await expect(panel(page).getByRole('textbox',{name:'Name (required)',exact:true})).toHaveValue('appointment-planning');
  await expect(panel(page)).toContainText('guide.md');
});

test('SP03 close preserves newer outside focus',async({page})=>{
  await installSkillImport(page);await page.setViewportSize({width:1440,height:1000});await page.goto('/configuration/skills');
  const chooser=await choose(page);await chooser.setFiles(skillPackage);await expect(panel(page).getByRole('textbox',{name:'Name (required)',exact:true})).toHaveValue('appointment-planning');
  await clickSettledClose(panel(page).getByRole('button',{name:'Close import',exact:true}));
  const search=page.getByRole('searchbox',{name:'Search skills',exact:true});await search.focus();
  await expect(panel(page)).toHaveCount(0);await expect(search).toBeFocused();
});

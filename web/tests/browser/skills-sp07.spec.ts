import { availabilityButton, availabilityEditor, saveAvailability, changeAvailability, expectAvailability } from './availability-actions';
import{expect,test}from'@playwright/test';
import type{Page}from'@playwright/test';
import{installSkillAvailability,skillBinding,skillsDemoPath}from'../fixtures/skills/sp07';
const toggle=(p:Page,name='appointment-scheduling')=>availabilityButton(p,name);
const dialog=(p:Page)=>availabilityEditor(p);
const row=(p:Page,name='appointment-scheduling')=>p.getByRole('table',{name:'Skills',exact:true}).getByRole('row').filter({hasText:name});
async function open(page:Page, tenant=false) {
  await page.goto('/configuration/skills');
  if (tenant) {
    const scopeButton = page.getByRole('button', { name: /^Switch scope\. Current:/ }).filter({ visible: true });
    await scopeButton.click();
    const picker = page.locator('[data-acorn-popover-content]:visible').filter({ has: page.getByRole('heading', { name: 'Switch scope', exact: true }) });
    await picker.getByRole('combobox', { name: 'Product', exact: true }).click();
    await picker.getByRole('option', { name: 'Tenant level', exact: true }).click();
    await picker.getByRole('button', { name: 'Apply context', exact: true }).click();
    await expect(scopeButton).toHaveAccessibleName('Switch scope. Current: Tenant level');
  }
  await expect(page.getByRole('button', { name: 'Open appointment-scheduling', exact: true })).toBeVisible();
}
async function confirm(p:Page){await changeAvailability(toggle(p));}

test('local/skill.availability.confirm',async({page})=>{const api=await installSkillAvailability(page);await open(page,true);await toggle(page).click();await expect(dialog(page)).toContainText('appointment-scheduling');await expect(dialog(page)).toContainText('tenant');await expect(dialog(page)).toContainText('downstream');await expect(dialog(page)).toContainText('Existing agent assignments remain');expect(api.availabilityWrites).toEqual([]);});
test('local/skill.availability.cancel',async({page})=>{const api=await installSkillAvailability(page);await open(page,true);await toggle(page).click();await dialog(page).getByRole('button',{name:'Cancel',exact:true}).click();await expect(dialog(page)).toHaveCount(0);await expectAvailability(toggle(page), true);await expect(toggle(page)).toBeFocused();await toggle(page).click();await page.keyboard.press('Escape');await expect(dialog(page)).toHaveCount(0);expect(api.availabilityWrites).toEqual([]);});
test('local/skill.availability.toggle',async({page})=>{const api=await installSkillAvailability(page);await open(page,true);await confirm(page);await expectAvailability(toggle(page), false);expect(api.availabilityWrites).toHaveLength(1);expect(api.availabilityWrites[0]!.view).toBe('set-enabled');expect(api.availabilityWrites[0]!.body).toEqual({id:'skill-A',enabled:false});expect(api.availabilityWrites[0]!.url.searchParams.get('scopeType')).toBe('tenant');expect(api.details.get('skill-A')!.available).toBe(false);});
test('local/skill.availability.tenant-readback',async({page})=>{const api=await installSkillAvailability(page);await page.setViewportSize({width:1440,height:1000});await open(page,true);await page.getByRole('button',{name:'Open appointment-scheduling',exact:true}).click();const reads=api.detailReads.length,lists=api.reads.length;await toggle(page).press('Space');await saveAvailability(page);await expectAvailability(toggle(page), false);await expect(page.locator('acorn-panel[label="Skill details"]')).toContainText('Unavailable');expect(api.detailReads.length).toBeGreaterThan(reads);expect(api.reads.length).toBeGreaterThan(lists);expect(api.details.get('skill-A')!.agents).toEqual(['MainAgent']);});
test('local/skill.availability.scoped',async({page})=>{const api=await installSkillAvailability(page);await open(page);const reads=api.policyReads.length;await confirm(page);await expectAvailability(toggle(page), false);expect(api.availabilityWrites[0]!.view).toBe('upsert-binding');expect(api.availabilityWrites[0]!.body).toEqual({provider_id:'demo',path:skillsDemoPath,provider:'demo',scope_type:'department',scope_id:'customer-success',resource_type:'skill',resource_id:'skill-A',binding_action:'remove',binding_document:{enabled:false}});expect(api.policyReads.length).toBeGreaterThan(reads);await toggle(page).click();await saveAvailability(page);await expectAvailability(toggle(page), true);expect(api.availabilityWrites[1]!.body.binding_action).toBe('add');expect(api.records.find(row=>row.id==='skill-A')!.available).toBe(true);});
test('local/skill.availability.provenance',async({page})=>{const api=await installSkillAvailability(page);api.bindings.push(skillBinding('appointment-scheduling',false,0),{...skillBinding('skill-A',true,0),binding_action:'remove'},skillBinding('meeting-notes',true,1));await open(page);await expectAvailability(toggle(page), true);await expect(toggle(page)).toHaveAttribute('aria-description',/from Atlas/);await expect(toggle(page,'meeting-notes')).toHaveAttribute('aria-description',/Overridden for Customer success/);await expect(row(page,'system-planning')).toContainText('Tenant');});
test('local/skill.availability.pending',async({page})=>{const api=await installSkillAvailability(page);let release!:()=>void;api.beforeAvailability=()=>new Promise<void>(resolve=>{release=resolve;});await open(page);await confirm(page);await expect.poll(()=>api.availabilityWrites.length).toBe(1);await expect(toggle(page)).toBeDisabled();await page.keyboard.press('Escape');await expect(dialog(page)).toBeHidden();expect(api.availabilityWrites).toHaveLength(1);release();await expectAvailability(toggle(page), false);});
test('local/skill.availability.error',async({page})=>{const api=await installSkillAvailability(page);api.rejectAvailability=1;await open(page);await confirm(page);await expect(page.getByRole('alert')).toContainText('Unable to change availability');await expectAvailability(toggle(page), true);expect(api.bindings).toHaveLength(0);api.failConfirmation=1;await page.getByRole('button',{name:'Retry availability',exact:true}).click();await expect(page.getByRole('button',{name:'Check availability',exact:true})).toBeVisible();await expect(toggle(page)).toBeDisabled();expect(api.bindings).toHaveLength(1);await page.getByRole('button',{name:'Check availability',exact:true}).click();await expectAvailability(toggle(page), false);expect(api.availabilityWrites).toHaveLength(2);});

test('SP07 refreshes assignment eligibility across SPA navigation while retaining the assigned skill ID',async({page})=>{
 const api=await installSkillAvailability(page);await page.setViewportSize({width:1440,height:1000});
 await page.goto('/configuration/agents/10000000-0000-4000-8000-000000000002/skills');
 const assigned=page.getByRole('table',{name:'Selected Skills',exact:true});
 await expect(assigned.getByRole('row').filter({hasText:'appointment-scheduling'})).toBeVisible();await expect(assigned.getByRole('row').filter({hasText:'appointment-scheduling'})).not.toContainText('Not available');
 const before=api.agentResourceReads;await page.getByRole('link',{name:'Back to agents',exact:true}).click();await page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Skills',exact:true}).click();
 await confirm(page);await expectAvailability(toggle(page), false);
 await page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Agents',exact:true}).click();await page.getByRole('link',{name:'Appointment Scheduler',exact:true}).click();await page.getByRole('navigation',{name:'Agent sections',exact:true}).getByRole('link',{name:/^Skills/}).click();
 await expect(assigned.getByRole('row').filter({hasText:'appointment-scheduling'})).toContainText('Not available at Customer success');expect(api.agentResourceReads).toBeGreaterThan(before);await expect(assigned.locator('tbody tr')).toHaveCount(1);expect(api.availabilityWrites).toHaveLength(1);
});

test('SP07 native confirmation fits wide, narrow and RTL and restores the same row toggle',async({page})=>{
 await installSkillAvailability(page);await page.setViewportSize({width:1440,height:1000});await open(page);await toggle(page).focus();await page.keyboard.press('Space');await expect(dialog(page)).toBeVisible();await expect(dialog(page).locator(':focus')).toHaveCount(1);await page.screenshot({path:`${process.env.SKILLS_CAPTURE_DIR??'/tmp'}/skills-sp07-wide.png`});
 await page.setViewportSize({width:390,height:844});expect(await dialog(page).evaluate(el=>el.getBoundingClientRect().width<=innerWidth)).toBe(true);await page.screenshot({path:`${process.env.SKILLS_CAPTURE_DIR??'/tmp'}/skills-sp07-narrow.png`});await page.emulateMedia({reducedMotion:'reduce'});await page.evaluate(()=>document.documentElement.dir='rtl');await expect(dialog(page)).toHaveCSS('direction','rtl');await page.screenshot({path:`${process.env.SKILLS_CAPTURE_DIR??'/tmp'}/skills-sp07-rtl.png`});await page.keyboard.press('Escape');await expect(toggle(page)).toBeFocused();await toggle(page).press('Space');await saveAvailability(page);await expectAvailability(toggle(page), false);await expect(toggle(page)).toBeFocused();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
});

test('SP07 static demo availability uses independent policy readback within the current workspace',async({page})=>{
 await page.route('**/api/runtime-config',async route=>{const response=await route.fetch(),config=await response.json();await route.fulfill({json:{...config,mode:'preview',agentflow:{...config.agentflow,enabled:false}}});});await page.goto('/configuration/skills');const available=toggle(page,'Appointment scheduling');await available.click();await saveAvailability(page);await expectAvailability(available, false);await page.getByRole('button',{name:'Open Appointment scheduling',exact:true}).click();await expect(page.locator('acorn-panel[label="Skill details"]')).toContainText('Unavailable');
});

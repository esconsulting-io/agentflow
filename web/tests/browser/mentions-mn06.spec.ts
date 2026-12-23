import { saveAvailability, changeAvailability, expectAvailability } from './availability-actions';
import {test,expect} from '@playwright/test';
import {mentionDeferred,mentionQuery} from './mentions-fixture';
import {mentionPanel,openMention} from './mentions-mn02-fixture';
import {editMention,mentionEditor} from './mentions-mn03-fixture';
import {launchSearch,openSearch,runSearch,searchSection,searchQuery} from './mentions-mn05-fixture';
import {installMentionAvailability,availabilityRow,enabledSwitch,invalidations,switchToBoreal,confirmDiscard} from './mentions-mn06-fixture';
import { clickSettledClose } from './drawer-actions';

test('local/mention.availability.toggle',async({page})=>{
 const api=await installMentionAvailability(page);
 await page.goto('/configuration/mentions');await openMention(page);
 const details=mentionPanel(page);
 await expect(details.getByRole('heading',{name:'Priority',exact:true})).toBeFocused();

 const toggle=enabledSwitch(page);
 await expect(toggle).toBeEnabled();
 await toggle.focus();
 await expect(toggle).toBeFocused();
 await page.keyboard.press('Space');await saveAvailability(page);
 await expectAvailability(toggle, false);await expect(toggle).toBeEnabled();
 await expect(details.getByRole('region',{name:'Definition',exact:true})).toContainText('Disabled');
 expect(api.availabilityWrites[0]).toMatchObject({id:'mt-priority-A',key:'priority',enabled:false,kind:'availability'});
 expect(api.writes).toHaveLength(0);

 await clickSettledClose(details.getByRole('button',{name:'Close mention details',exact:true}));
 await changeAvailability(enabledSwitch(page,'Account'));
 await expectAvailability(enabledSwitch(page,'Account'), false);await expect(enabledSwitch(page,'Account')).toBeEnabled();
 expect(api.availabilityWrites[1]!.id).toBe('mt-account-A');
});
test('local/mention.availability.pending',async({page})=>{
 const api=await installMentionAvailability(page),held=mentionDeferred();api.availability.before=()=>held.promise;await page.goto('/configuration/mentions');try{await enabledSwitch(page).press('Space');await saveAvailability(page);await expect(enabledSwitch(page)).toBeDisabled();await expectAvailability(enabledSwitch(page), false);await expect(availabilityRow(page).getByRole('status')).toContainText('Updating availability');await expect(enabledSwitch(page,'Account')).toBeEnabled();await expect(mentionPanel(page)).toHaveCount(0);expect(api.availabilityWrites).toHaveLength(1);}finally{held.resolve();}await expect(enabledSwitch(page)).toBeEnabled();
});
test('local/mention.availability.error',async({page})=>{
 const api=await installMentionAvailability(page);api.availability.rejection=403;await page.goto('/configuration/mentions');await enabledSwitch(page).press('Space');await saveAvailability(page);await expectAvailability(enabledSwitch(page), true);await expect(availabilityRow(page).getByRole('alert')).toContainText('rejected');await expect(availabilityRow(page).getByRole('button',{name:'Retry availability change',exact:true})).toBeVisible();expect(api.details['mt-priority-A']!.is_enabled).toBe(true);expect(await invalidations(page)).toEqual([]);
});
test('local/mention.permissions.definition',async({page})=>{
 const api=await installMentionAvailability(page);for(const role of [false,null,true]){api.data.host.canManageTenant=role as boolean;await page.goto('/configuration/mentions');await openMention(page,role===true?'Account':'Priority');await expect(mentionPanel(page).getByRole('button',{name:'Edit',exact:true})).toHaveCount(0);await expect(mentionPanel(page).getByRole('button',{name:'Delete',exact:true})).toHaveCount(0);}expect(api.writes).toHaveLength(0);expect(api.availabilityWrites).toHaveLength(0);
});
test('local/mention.permissions.availability',async({page})=>{
 const api=await installMentionAvailability(page);for(const role of [false,null]){api.data.host.canManageTenant=role as boolean;await page.goto('/configuration/mentions');await expect(enabledSwitch(page)).toBeDisabled();await expect(availabilityRow(page)).toContainText(role===null?'Checking management permission':'Management permission is required');}expect(api.availabilityWrites).toHaveLength(0);
});
test('local/mention.context.switch',async({page})=>{
 await installMentionAvailability(page);await page.setViewportSize({width:1600,height:1000});await page.goto('/configuration/mentions');await editMention(page);await mentionEditor(page).getByLabel('Description',{exact:true}).fill('Atlas draft only');const picker=await switchToBoreal(page);await expect(page.getByRole('alertdialog')).toBeVisible();await page.getByRole('button',{name:'Keep editing',exact:true}).click();await expect(mentionEditor(page).getByLabel('Description',{exact:true})).toHaveValue('Atlas draft only');await switchToBoreal(page);await confirmDiscard(page);await expect(picker).toHaveAccessibleName(/Boreal$/);await expect(mentionPanel(page)).toHaveCount(0);await openSearch(page);await expect(searchQuery(page)).toHaveValue('');await expect(mentionPanel(page)).not.toContainText('Atlas draft only');
});
test('local/mention.availability.readback',async({page})=>{
 const api=await installMentionAvailability(page),held=mentionDeferred();await page.goto('/configuration/mentions');api.state.beforeRead=()=>held.promise;try{await enabledSwitch(page).press('Space');await saveAvailability(page);await expect.poll(()=>api.state.readCount).toBe(1);await expect(enabledSwitch(page)).toBeDisabled();expect(await invalidations(page)).toEqual([]);expect(api.availabilityWrites).toHaveLength(1);}finally{held.resolve();}await expect(enabledSwitch(page)).toBeEnabled();await expect.poll(async()=>(await invalidations(page)).length).toBe(1);expect(api.calls.find(c=>c.view==='detail')).toMatchObject({id:'mt-priority-A',includeSourceConfig:'false'});
});
test('local/mention.availability.unconfirmed',async({page})=>{
 const api=await installMentionAvailability(page);api.availability.outcome='unknown-applied';await page.goto('/configuration/mentions');await enabledSwitch(page).press('Space');await saveAvailability(page);await expect(availabilityRow(page).getByRole('alert')).toContainText('unconfirmed');await expect(enabledSwitch(page)).toBeDisabled();await expect(availabilityRow(page).getByRole('button',{name:'Check saved state',exact:true})).toBeVisible();expect(api.details['mt-priority-A']!.is_enabled).toBe(false);expect(await invalidations(page)).toEqual([]);api.state.readFailure=true;await availabilityRow(page).getByRole('button',{name:'Check saved state',exact:true}).click();await expect(availabilityRow(page).getByRole('alert')).toContainText('Couldn’t check');expect(api.availabilityWrites).toHaveLength(1);
});
test('local/mention.availability.retry',async({page})=>{
 const api=await installMentionAvailability(page);api.availability.rejection=422;await page.goto('/configuration/mentions');await enabledSwitch(page).press('Space');await saveAvailability(page);await expect(availabilityRow(page).getByRole('alert')).toBeVisible();api.availability.rejection=0;await availabilityRow(page).getByRole('button',{name:'Retry availability change',exact:true}).click();await expectAvailability(enabledSwitch(page), false);await expect(enabledSwitch(page)).toBeEnabled();await expect(availabilityRow(page).getByRole('alert')).toHaveCount(0);expect(api.availabilityWrites).toHaveLength(2);expect(api.availabilityWrites[0]!.operationId).not.toBe(api.availabilityWrites[1]!.operationId);
 api.availability.outcome='unknown-unapplied';await enabledSwitch(page).press('Space');await saveAvailability(page);await expect(availabilityRow(page).getByRole('button',{name:'Check saved state',exact:true})).toBeVisible();await availabilityRow(page).getByRole('button',{name:'Check saved state',exact:true}).click();await expectAvailability(enabledSwitch(page), false);await expect(enabledSwitch(page)).toBeEnabled();expect(api.availabilityWrites).toHaveLength(3);
});
test('local/mention.edit.switch-identity',async({page})=>{
 const api=await installMentionAvailability(page);await page.goto('/configuration/mentions');await editMention(page);await mentionEditor(page).getByLabel('Name',{exact:true}).fill('Local A name');await openMention(page,'Support case');await expect(page.getByRole('alertdialog')).toContainText('Discard unsaved mention changes');await page.getByRole('button',{name:'Keep editing',exact:true}).click();await expect(mentionEditor(page).getByLabel('Name',{exact:true})).toHaveValue('Local A name');await openMention(page,'Support case');await confirmDiscard(page);await expect(mentionPanel(page).getByRole('heading',{level:2})).toHaveText('Support case');expect(api.writes).toHaveLength(0);expect(api.calls.filter(c=>c.view==='detail').at(-1)!.id).toBe('mt-external-A');
});
test('local/mention.context.stale',async({page})=>{
 const api=await installMentionAvailability(page),held=mentionDeferred();api.search.response=r=>[{id:'same-option',name:r.context.includes('boreal')?'Boreal result':'Retired Atlas result'}];api.search.before=r=>r.context.includes('boreal')?Promise.resolve():held.promise;await page.goto('/configuration/mentions');await openSearch(page);await runSearch(page,'old');const picker=await switchToBoreal(page);await expect(picker).toHaveAccessibleName(/Boreal$/);await expect(mentionPanel(page)).toHaveCount(0);await openSearch(page);await runSearch(page,'new');await expect(searchSection(page)).toContainText('Boreal result');held.resolve();await expect(searchSection(page)).not.toContainText('Retired Atlas result');expect(api.requests[0]!.context).not.toBe(api.requests[1]!.context);
});
test('local/mention.operation.navigation',async({page})=>{
 const api=await installMentionAvailability(page);api.availability.outcome='unknown-applied';await page.goto('/configuration/mentions');await openMention(page);await expect(mentionPanel(page).getByRole('heading',{name:'Priority',exact:true})).toBeFocused();await enabledSwitch(page).press('Space');await saveAvailability(page);await expect(mentionPanel(page).getByRole('alert')).toContainText('unconfirmed');await clickSettledClose(mentionPanel(page).getByRole('button',{name:'Close mention details',exact:true}));await expect(mentionPanel(page)).toBeVisible();await openMention(page,'Account');await expect(mentionPanel(page).getByRole('heading',{level:2})).toHaveText('Priority');await page.getByRole('link',{name:'Agents',exact:true}).first().press('Enter');await expect(page).toHaveURL(/\/configuration\/mentions$/);await expect(page.getByRole('button',{name:/^Switch scope\. Current:/}).filter({visible:true})).toBeDisabled();await mentionPanel(page).getByRole('button',{name:'Check saved state',exact:true}).click();await expect(enabledSwitch(page)).toBeEnabled();expect(api.availabilityWrites).toHaveLength(1);
});
test('local/mention.consumer.invalidation',async({page})=>{
 const api=await installMentionAvailability(page);await page.goto('/configuration/mentions');await openSearch(page);await runSearch(page,'alpha');await expect(searchSection(page).getByRole('listitem')).toHaveCount(2);await enabledSwitch(page).press('Space');await saveAvailability(page);await expect(enabledSwitch(page)).toBeEnabled();await expect(searchSection(page)).toHaveCount(0);expect(await invalidations(page)).toEqual([{contextKey:api.availabilityWrites[0]!.context,id:'mt-priority-A',key:'priority',reason:'availability',invalidate:['manifest','search']}]);await enabledSwitch(page).press('Space');await saveAvailability(page);await launchSearch(page);await expect(searchQuery(page)).toHaveValue('');await searchQuery(page).press('Escape');await mentionPanel(page).getByRole('button',{name:'Edit',exact:true}).click();await mentionEditor(page).getByLabel('Description',{exact:true}).fill('Saved metadata invalidates consumers');await mentionEditor(page).getByRole('button',{name:'Save',exact:true}).click();await expect(mentionEditor(page)).toHaveCount(0);expect((await invalidations(page)).at(-1)).toMatchObject({id:'mt-priority-A',reason:'definition',invalidate:['manifest','search']});expect(api.writes).toHaveLength(1);
});

import {test,expect} from '@playwright/test';
import {installCaps,budget,cap,edit,save,openBudget,openEditor} from './cost-cap-fixture';
import {installUsers,userBudgets,userEditor,userField,userEdit,userMenuButton,openUser} from './cost-user-fixture';

test('Cost SDK compatibility — an unknown tenant override is readable but cannot be mistaken for inheritance',async({page})=>{
 const api=await installCaps(page);Object.assign(api.records.budget,{explicit_cap_known:false});await openBudget(page);
 await expect(edit(page)).toBeDisabled();await expect(budget(page)).toContainText('Current override could not be verified.');
 await expect(budget(page)).not.toContainText('Inherited / default cap');expect(api.writes).toHaveLength(0);
 Object.assign(api.records.budget,{explicit_cap_known:true});await budget(page).getByRole('button',{name:'Reload budget settings',exact:true}).click();await expect(edit(page)).toBeEnabled();await expect(edit(page)).toBeFocused();await edit(page).click();await expect(cap(page)).toHaveValue('40');
});
test('Cost SDK compatibility — unknown user override retains effective data and offers a read-only reload',async({page})=>{
 const api=await installUsers(page);Object.assign(api.users.get('cost-user-1')!,{explicit_cap_known:false});await userBudgets(page);await openUser(page);
 await expect(userEditor(page)).toContainText('Current override could not be verified.');await expect(userEditor(page)).toContainText('Effective cap: $20.00');await expect(userField(page)).toBeDisabled();await expect(userEditor(page).getByRole('button',{name:'Save user cap',exact:true})).toBeDisabled();
 Object.assign(api.users.get('cost-user-1')!,{explicit_cap_known:true});await userEditor(page).getByRole('button',{name:'Reload saved user cap',exact:true}).click();await expect(userField(page)).toBeEnabled();await expect(userField(page)).toBeFocused();await expect(userField(page)).toHaveValue('20');expect(api.userWrites).toHaveLength(0);
});
test('Cost SDK compatibility — acknowledged cap update still requires known explicit readback',async({page})=>{
 const api=await installCaps(page);api.beforeWrite=async view=>{if(view==='cap')Object.assign(api.records.budget,{explicit_cap_known:false});};await openBudget(page);await openEditor(page);await cap(page).fill('71');await save(page).click();
 const check=budget(page).getByRole('button',{name:'Check saved budget',exact:true});await expect(check).toBeVisible();await expect(save(page)).toBeDisabled();await expect(budget(page)).not.toContainText('Cap saved.');expect(api.writes).toHaveLength(1);
 Object.assign(api.records.budget,{explicit_cap_known:true});await check.click();await expect(budget(page)).toContainText('Cap saved.');await expect(edit(page)).toBeFocused();expect(api.writes).toHaveLength(1);
});
test('Cost SDK compatibility — acknowledged user update cannot confirm missing override metadata',async({page})=>{
 for(const base of ['P','N']as const){
  const api=await installUsers(page,base);api.beforeWrite=async view=>{if(view==='userCap')Object.assign(api.users.get('cost-user-1')!,{explicit_cap_known:false});};await userBudgets(page);await openUser(page,base);await userField(page).fill('71');await userEditor(page,base).getByRole('button',{name:'Save user cap',exact:true}).click();
  const check=userEditor(page,base).getByRole('button',{name:'Check saved user cap',exact:true});await expect(check).toBeVisible();await expect(userEditor(page,base).getByRole('button',{name:'Save user cap',exact:true})).toBeDisabled();expect(api.userWrites).toHaveLength(1);
  Object.assign(api.users.get('cost-user-1')!,{explicit_cap_known:true});await check.click();await expect(userEditor(page,base)).toHaveCount(0);await expect(userMenuButton(page)).toBeFocused();expect(api.userWrites).toHaveLength(1);
 }
});

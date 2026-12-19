import type{Page}from'@playwright/test';
import{installSkillAuthoringPersistence}from'./sp11';
export const skillsPermissions={read:true,create:true,update:true,delete:true,availability:true,authoring:true};
export async function installSkillContext(page:Page){
 const api=Object.assign(await installSkillAuthoringPersistence(page),{access:{state:'ready',permissions:{...skillsPermissions}},accessReads:[]as URL[],beforeAccess:async()=>{}});
 await page.route('**/demo/skills-access.json*',async route=>{const url=new URL(route.request().url());api.accessReads.push(url);await api.beforeAccess();await route.fulfill({json:{provider_id:url.searchParams.get('provider'),path:JSON.parse(url.searchParams.get('path')??'[]'),...structuredClone(api.access)}});});return api;
}

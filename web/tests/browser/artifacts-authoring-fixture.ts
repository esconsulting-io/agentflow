import {expect} from '@playwright/test';
import type {BrowserContext,Page} from '@playwright/test';
import {connectArtifacts} from './artifacts-sdk-fixture';
import {sdkArtifactsApi} from '../fixtures/sdk-artifacts-api';
export const artifactDraftPanel=(page:Page)=>page.locator('acorn-panel[label="Artifact draft"]');
export async function startArtifactDesign(context:BrowserContext,page:Page,prepare?:(wire:ReturnType<typeof sdkArtifactsApi>)=>void){
 const wire=sdkArtifactsApi();prepare?.(wire);
 await connectArtifacts(context,page,wire);
 await expect(page.getByRole('table',{name:'Artifact types',exact:true})).toBeVisible({timeout:15000});
 await page.getByRole('button',{name:'New artifact',exact:true}).click();
 await page.getByRole('textbox',{name:'Name (required)',exact:true}).fill('  Seed title  ');await page.getByRole('textbox',{name:'Description (required)',exact:true}).fill('  Seed description  ');
 await page.getByRole('button',{name:'Open artifact design chat',exact:true}).click();
 await expect(page).toHaveURL(/\/chat\/conversations/,{timeout:3000});return wire;
}
export async function openArtifactDraft(context:BrowserContext,page:Page,prepare?:(wire:ReturnType<typeof sdkArtifactsApi>)=>void){
 const wire=await startArtifactDesign(context,page,prepare);await page.getByRole('button',{name:'Open artifact draft',exact:true}).first().click();await expect(artifactDraftPanel(page)).toBeVisible();return wire;
}
export async function editArtifactDraft(page:Page){await artifactDraftPanel(page).getByRole('button',{name:/^Actions for /}).click();await page.getByRole('menuitem',{name:'Edit source'}).click();await expect(artifactDraftPanel(page).getByRole('textbox',{name:'A2MDX source',exact:true})).toBeVisible();}
export const savedDraftWrites=(wire:ReturnType<typeof sdkArtifactsApi>)=>wire.calls.filter(call=>call.method==='PATCH'&&call.path.endsWith('/content'));
export const finalizations=(wire:ReturnType<typeof sdkArtifactsApi>)=>wire.calls.filter(call=>call.method==='POST'&&call.path==='/api/v1/artifact-types/from-draft');

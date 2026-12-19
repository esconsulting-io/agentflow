import type{Page}from'@playwright/test';
import{installSkillAuthoring}from'./sp09';
export async function installSkillAuthoringFiles(page:Page){const api=await installSkillAuthoring(page);api.authoringArtifact.content.files={'references/new-file.md':'first','references/new-file-2.md':'second'};return api;}

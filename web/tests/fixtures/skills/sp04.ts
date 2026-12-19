import type { Page } from '@playwright/test';
import { installSkillImport } from './sp03';
export async function installSkillEditor(page: Page) {
  const api = await installSkillImport(page);
  for (const detail of api.details.values()) Object.assign(detail,{editable:detail.source!=='System',required_tools:['schedule_appointment']});
  return api;
}

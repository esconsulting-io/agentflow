import type { Page } from '@playwright/test';
import { installSkillEditor } from './sp04';
export async function installSkillBundle(page: Page, empty=false) {
  const api = await installSkillEditor(page);
  if (empty) api.details.get('skill-A')!.files=[];
  return api;
}

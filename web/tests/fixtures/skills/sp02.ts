import type { Page } from '@playwright/test';
import { installSkills, skillRecords } from './shared';
import type { SkillsDetail } from '../../../src/lib/skills';

export const playbook = '# Appointment playbook\nUse the scheduling tool.';
export async function installSkillDetails(page: Page) {
  const catalog = await installSkills(page);
  const api = Object.assign(catalog, {
    details: new Map<string, SkillsDetail>(skillRecords.map(record => [record.id, {
      ...structuredClone(record),
      source: record.source as SkillsDetail['source'],
      description: record.id === 'skill-A' ? 'Saved appointment guidance.' : record.description,
      body: record.id === 'skill-A' ? playbook : '',
      files: record.id === 'skill-A' ? [{ path: 'references/guide.md', size: 20 }, { path: 'scripts/check.py', size: 15 }] : [],
      revision: 7,
    }])),
    files: new Map([['skill-A:references/guide.md', '# Guide\nUse schedule'], ['skill-A:scripts/check.py', 'print("ready")\n']]),
    detailErrors: new Set<string>(), fileErrors: new Set<string>(),
    detailReads: [] as { id: string; includeDisabled: boolean }[],
    detailCompleted: [] as string[], fileReads: [] as string[], fileCompleted: [] as string[],
    beforeDetail: async (_id: string) => {}, beforeFile: async (_key: string) => {},
  });
  await page.route('**/demo/catalogs/skills.json*', async route => {
    const url = new URL(route.request().url()), view = url.searchParams.get('view'), id = url.searchParams.get('id') ?? '';
    if (!view || view==='effective') { await route.fallback(); return; }
    if (view === 'detail') {
      api.detailReads.push({ id, includeDisabled: url.searchParams.get('include_unavailable') === 'true' });
      const value = structuredClone(api.details.get(id));
      await api.beforeDetail(id);
      await route.fulfill(api.detailErrors.has(id) || !value ? { status: 503, body: 'Explicit detail fixture failure' } : { json: { detail: value } });
      api.detailCompleted.push(id);
    } else if (view === 'file') {
      const key = `${id}:${url.searchParams.get('path') ?? ''}`;
      api.fileReads.push(key);
      const content = api.files.get(key);
      await api.beforeFile(key);
      await route.fulfill(api.fileErrors.has(key) || content === undefined ? { status: 503, body: 'Explicit file fixture failure' } : { json: { content } });
      api.fileCompleted.push(key);
    } else await route.fulfill({ status: 400, body: 'Unknown fixture view' });
  });
  return api;
}

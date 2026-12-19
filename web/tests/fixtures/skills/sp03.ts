import type { Page } from '@playwright/test';
import { installSkillDetails } from './sp02';
export const skillPackage = [
  { name: 'SKILL.md', mimeType: 'text/markdown', buffer: Buffer.from('---\nname: appointment-planning\ndescription: Plan appointments\ntags: [scheduling]\n---\n# Steps') },
  { name: 'guide.md', mimeType: 'text/markdown', buffer: Buffer.from('# Guide') },
];
export async function installSkillImport(page: Page) {
  const details = await installSkillDetails(page);
  const files: Record<string,string> = { 'references/guide.md': '# Guide' };
  const api = Object.assign(details, {
    preview: { name: 'appointment-planning', description: 'Plan appointments', body: '# Steps', tags: ['scheduling'], files, required_tools: ['schedule_appointment'] },
    previews: [] as { files: Record<string,string>; context: URL }[],
    creates: [] as unknown[], failPreview: false,
    beforePreview: async () => {},
  });
  page.on('request', request => {
    if (!['GET', 'HEAD'].includes(request.method()) && new URL(request.url()).searchParams.get('view') !== 'import-preview') api.creates.push({ url: request.url(), body: request.postData() });
  });
  await page.route('**/demo/catalogs/skills.json*', async route => {
    const url = new URL(route.request().url());
    if (url.searchParams.get('view') !== 'import-preview') { await route.fallback();return; }
    api.previews.push({ files: route.request().postDataJSON().files, context: url });
    await api.beforePreview();
    await route.fulfill(api.failPreview ? { status: 503, body: 'Explicit preview failure' } : { json: { preview: structuredClone(api.preview) } });
  });
  return api;
}

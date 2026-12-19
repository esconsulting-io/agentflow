import { setTimeout as wait } from 'node:timers/promises';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const paths = ['/', '/api/runtime-config', '/assets/closed-site-check.js'];

async function answer(url, request) {
  try {
    const response = await request(url, { redirect: 'manual', signal: AbortSignal.timeout(15_000) });
    const location = response.headers.get('location');
    const host = location && URL.canParse(location) ? new URL(location) : null;
    return { closed: response.status === 302 && host?.protocol === 'https:' && host.hostname.endsWith('.cloudflareaccess.com'), detail: String(response.status) };
  } catch (error) {
    return { closed: false, detail: error.cause?.code ?? error.name };
  }
}

export async function unprotectedPaths(origin, { request = fetch, attempts = 20, delay = 15_000 } = {}) {
  for (let attempt = 1; ; attempt += 1) {
    const answers = await Promise.all(paths.map(async path => ({ path, ...await answer(`${origin}${path}`, request) })));
    const open = answers.filter(item => !item.closed).map(item => `${item.path} (${item.detail})`);
    if (open.length === 0 || attempt === attempts) return open;
    await wait(delay);
  }
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const open = await unprotectedPaths(process.argv[2]);
  if (open.length) {
    console.error(`::error::Cloudflare Access does not protect ${open.join(', ')}. Create an Access application for the whole hostname.`);
    process.exitCode = 1;
  } else console.log('Cloudflare Access answers for every checked path.');
}

import { provide, type InjectionKey } from 'vue';
import { z } from 'zod';
import type { WorkspaceSession } from './core-session';
import { hasSessionAuthorization } from './local-session';

const faces = z
  .array(
    z.object({
      family: z.string(),
      weight: z.number().int(),
      italic: z.boolean(),
      data: z.string().transform((value) => Uint8Array.from(atob(value), (c) => c.charCodeAt(0))),
    }),
  )
  .max(8);
export type LoadBrandFonts = (families: string[], signal: AbortSignal) => Promise<z.infer<typeof faces>>;
export const brandFontKey: InjectionKey<LoadBrandFonts> = Symbol('Brand fonts');

export function provideBrandFonts(session: () => WorkspaceSession) {
  provide(brandFontKey, async (families, signal) => {
    const client = session();
    const headers = new Headers(await client.auth.headers());
    if (!hasSessionAuthorization(client, headers) || client !== session()) throw Error('Session changed');
    for (const [key, value] of Object.entries(client.transport.extra_headers)) {
      if (!key.toLowerCase().startsWith('x-agentflow-scope-')) headers.set(key, value);
    }
    const url = new URL(client.endpoint + '/api/v1/brand-fonts');
    for (const family of new Set(families)) url.searchParams.append('family', family);
    const response = await fetch(url, { headers, signal, cache: 'no-store', redirect: 'error' });
    if (response.status === 404) return [];
    if (!response.ok || session() !== client) throw Error('Could not load brand fonts');
    return faces.parse(await response.json());
  });
}

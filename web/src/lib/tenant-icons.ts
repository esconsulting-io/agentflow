import {
  deleteIconApiV1IconsAssetIdDelete, getIconImageApiV1IconsAssetIdImageGet, listIconsApiV1IconsGet,
  renameIconApiV1IconsAssetIdPatch, uploadIconApiV1IconsPost, type IconRecord,
} from '@es-agentflow/sdk';
import type { coreSession, WorkspaceSession } from './core-session.ts';
import { scopedCoreSession } from './scoped-core-session.ts';
import { hasSessionAuthorization } from './local-session.ts';

export type TenantIcon = IconRecord;
type RequestOptions = ReturnType<ReturnType<typeof coreSession>>;
export interface IconLibrary {
  icons: TenantIcon[];
  can_manage: boolean;
  max_icons: number;
  max_upload_bytes: number;
}
export interface TenantIcons {
  list(signal: AbortSignal): Promise<IconLibrary>;
  image(id: string): Promise<Blob>;
  upload(name: string, file: File, signal: AbortSignal): Promise<TenantIcon>;
  rename(id: string, name: string, signal: AbortSignal): Promise<TenantIcon>;
  remove(id: string, signal: AbortSignal): Promise<void>;
}

export const isTenantIcon = (value?: string | null): value is string =>
  !!value && value.length === 36 && /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/.test(value);

export function iconFileError(file: File, limit: number) {
  if (!file.size || !['image/png', 'image/svg+xml'].includes(file.type)) return 'Choose a PNG or SVG file.';
  if (file.size > limit) return `Choose a file no larger than ${limit / 1048576} MiB.`;
  return '';
}

function parseIcon(raw: unknown): TenantIcon {
  const icon = raw as TenantIcon;
  if (!isTenantIcon(icon?.id) || typeof icon.name !== 'string' || !icon.name.trim()) throw Error('Invalid tenant icon.');
  return { id: icon.id, name: icon.name };
}
function parseLibrary(raw: unknown): IconLibrary {
  const library = { max_icons: 100, max_upload_bytes: 1048576, ...(raw as Partial<IconLibrary>) };
  if (!Array.isArray(library?.icons) || !Number.isSafeInteger(library.max_icons) || library.max_icons < 0 ||
      !Number.isSafeInteger(library.max_upload_bytes) || library.max_upload_bytes <= 0) throw Error('Invalid icon library.');
  const icons = library.icons.map(parseIcon);
  if (new Set(icons.map(icon => icon.id)).size !== icons.length) throw Error('Duplicate tenant icon.');
  return { icons, can_manage: library.can_manage === true, max_icons: library.max_icons, max_upload_bytes: library.max_upload_bytes };
}

export function sdkTenantIcons(client: WorkspaceSession, fetcher: typeof fetch = fetch): TenantIcons {
  const tenant = () => new Headers(client.transport.extra_headers).get('x-agentflow-tenant');
  const selected = tenant();
  const images = new Map<string, Promise<Blob>>();
  let authorization: string | null = null;
  let library: IconLibrary | undefined;
  let latestRead = 0;
  const changed = () => Error('The active account changed. Reopen the icon picker.');
  async function credentials() {
    const headers = new Headers(await client.auth.headers());
    if (!hasSessionAuthorization(client, headers) || tenant() !== selected) throw changed();
    return headers.get('authorization') ?? '';
  }
  async function current() {
    const token = await credentials();
    if (token !== authorization) {
      authorization = token;
      images.clear();
      library = undefined;
    }
    return token;
  }
  async function request<T>(token: string, signal: AbortSignal, run: (options: RequestOptions) => Promise<T>) {
    const session = scopedCoreSession(client, null, (input, init) => {
      if ((new Headers(init?.headers).get('authorization') ?? '') !== token || tenant() !== selected) throw changed();
      return fetcher(input, { ...init, cache: 'no-store', redirect: 'error' });
    });
    const result = await run(session(signal)());
    if (token !== authorization || token !== await credentials()) throw changed();
    signal.throwIfAborted();
    return result;
  }
  async function manager(id?: string) {
    const token = await current();
    if (!library) throw changed();
    if (!library.can_manage) throw Error('You cannot manage tenant icons.');
    if (id !== undefined && !library.icons.some(icon => icon.id === id)) throw Error('This icon is no longer available.');
    return { token, library };
  }
  return {
    async list(signal) {
      const ticket = ++latestRead;
      try {
        const token = await current();
        const { data } = await request(token, signal, options => listIconsApiV1IconsGet(options));
        if (ticket === latestRead) library = parseLibrary(data);
        if (!library) throw changed();
        return library;
      } catch (error) {
        if (ticket === latestRead && !signal.aborted) library = undefined;
        throw error;
      }
    },
    async image(id) {
      if (!isTenantIcon(id)) throw Error('Invalid icon ID.');
      const token = await current();
      const existing = images.get(id);
      if (existing) return existing;
      const signal = new AbortController().signal;
      const pending = request(token, signal, async options => {
        const { data } = await getIconImageApiV1IconsAssetIdImageGet({
          ...options, path: { asset_id: id }, headers: { Accept: 'image/png' }, parseAs: 'blob',
        });
        if (!(data instanceof Blob) || data.type.split(';')[0] !== 'image/png') throw Error('Icon unavailable.');
        return data;
      });
      if (images.size >= 100) images.delete(images.keys().next().value!);
      images.set(id, pending);
      try { return await pending; }
      catch (error) { if (images.get(id) === pending) images.delete(id); throw error; }
    },
    async upload(name, file, signal) {
      const { token, library } = await manager();
      const invalid = iconFileError(file, library.max_upload_bytes);
      if (invalid) throw Error(invalid);
      if (library.icons.length >= library.max_icons) throw Error('The icon library is full.');
      const result = await request(token, signal, options => uploadIconApiV1IconsPost({
        ...options, body: { name: name.trim(), file },
      }));
      return parseIcon(result.data);
    },
    async rename(id, name, signal) {
      const { token } = await manager(id);
      const result = await request(token, signal, options => renameIconApiV1IconsAssetIdPatch({
        ...options, path: { asset_id: id }, body: { name: name.trim() },
      }));
      const icon = parseIcon(result.data);
      if (icon.id !== id) throw Error('The renamed icon could not be confirmed.');
      return icon;
    },
    async remove(id, signal) {
      const { token } = await manager(id);
      await request(token, signal, options => deleteIconApiV1IconsAssetIdDelete({ ...options, path: { asset_id: id } }));
      images.delete(id);
    },
  };
}

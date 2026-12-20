import type { WorkspaceSession } from './core-session.ts';
import type { WorkspaceContext } from './workspace-scope.ts';
import { scopedCoreSession } from './scoped-core-session.ts';

export interface Field {
  name: string;
  label: string;
  kind: 'text' | 'long_text' | 'secret' | 'choice' | 'multiple' | 'number' | 'boolean';
  options: string[];
  default: string | string[] | number | boolean | null;
}
export interface Section {
  name: string;
  title: string;
  fields: Field[];
  values: Record<string, unknown>;
  errors: Record<string,string>;
  secret_set: Record<string,boolean>;
  inherited: Record<string,unknown>;
  inherited_secret_set: string[];
  removed: string[];
}
export interface Settings { version: number; sections: Section[] }

export async function settingsRequest(session: WorkspaceSession, context: WorkspaceContext, signal: AbortSignal, edit?: {
  section: string; version: number; changes: Record<string,unknown>;
}): Promise<Settings> {
  const path = context.path;
  const query = new URLSearchParams();
  if (path) {
    query.set('provider_id', path.scope.provider);
    for (const ref of path.path) query.append('path', ref.scope_type + ':' + ref.scope_id);
  }
  const url = '/api/v1/admin/scopes/extension-settings' + (path ? '?' + query : '');
  const {client, ...options} = scopedCoreSession(session, path)(signal)();
  if (edit) await client.patch({...options,url,body:edit,headers:{'Content-Type':'application/json'}});
  const {data} = await client.get({...options,url});
  const result = data as Settings;
  if (!Array.isArray(result?.sections) || !Number.isSafeInteger(result.version)) throw new Error('Invalid extension settings.');
  return result;
}

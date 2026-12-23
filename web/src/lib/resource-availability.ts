import type { EffectiveConfig, ScopePath, ScopeRef } from './responses/resources/admin_scopes.ts';

export interface AvailabilitySource {
  key?: string;
  target: string;
  createdIn: string;
  local: boolean;
  localResourceId?: string;
  parent?: { name: string; enabled?: boolean };
}

type Ref = Pick<ScopeRef, 'scope_type' | 'scope_id'>;
const matches = (a: Ref, b: Ref) => a.scope_type === b.scope_type && a.scope_id === b.scope_id;

export function availabilitySource(path: ScopePath | null, config: EffectiveConfig | null, type: string,
  ids: string[], baseline?: boolean, owner?: Ref | null): AvailabilitySource {
  if (!path) return { target: 'This tenant', createdIn: 'This tenant', local: false };
  const label = (ref: Ref) => path.segments.find(s => matches(s.ref, ref))?.display_name || ref.scope_id;
  const target = label(path.scope);
  const key = JSON.stringify([path.scope.provider,path.scope.scope_type,path.scope.scope_id,type,ids[0]]);
  const bindings = config?.resource_bindings.filter(b => b.resource_type === type && ids.includes(b.resource_id)
    && b.provider === path.scope.provider && path.path.some(ref => matches(ref, b))) ?? [];
  const creation = bindings.find(b => b.binding_document.scoped_creation === true ||
    typeof b.binding_document.scoped_creation_scope_type === 'string');
  const doc = creation?.binding_document;
  const origin = owner ?? (typeof doc?.scoped_creation_scope_type === 'string' && typeof doc.scoped_creation_scope_id === 'string'
    ? { scope_type: doc.scoped_creation_scope_type, scope_id: doc.scoped_creation_scope_id } : creation);
  const here = !!origin && matches(origin, path.scope);
  const level = path.scope.scope_type === 'hq' ? 'HQ' : path.scope.scope_type.replaceAll('_', ' ');
  const createdIn = here ? 'This ' + (level === 'HQ' ? level : level.toLowerCase()) :
    origin && origin.scope_type !== 'tenant' ? label(origin) : 'Tenant';
  if (here) return { key, target, createdIn, local: false };
  let parent: AvailabilitySource['parent'] = { name: origin ? label(origin) : 'Tenant', enabled: baseline };
  let localResourceId: string | undefined;
  const newestFirst = bindings.slice().reverse();
  for (const ref of path.path) {
    const binding = newestFirst.find(b => matches(b, ref));
    if (!binding) continue;
    const enabled = typeof binding.binding_document.enabled === 'boolean' ? binding.binding_document.enabled :
      ['add','enable'].includes(binding.binding_action) ? true : ['remove','disable'].includes(binding.binding_action) ? false : undefined;
    if (enabled === undefined) continue;
    if (matches(ref, path.scope)) localResourceId = binding.resource_id;
    else parent = { name: label(ref), enabled };
  }
  return { key, target, createdIn, local: localResourceId !== undefined, localResourceId, parent };
}

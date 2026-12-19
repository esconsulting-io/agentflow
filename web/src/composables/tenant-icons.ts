import { inject, onScopeDispose, ref, watch, type ComputedRef, type InjectionKey } from 'vue';
import { isTenantIcon, type TenantIcons } from '../lib/tenant-icons';

export const tenantIconsKey: InjectionKey<ComputedRef<TenantIcons | undefined>> = Symbol('Tenant icons');

export function useTenantIconImages(ids: () => string[]) {
  const service = inject(tenantIconsKey, null);
  const images = ref<Record<string, string>>({});
  let generation = 0;
  function reset() {
    generation++;
    for (const url of Object.values(images.value)) URL.revokeObjectURL(url);
    images.value = {};
  }
  onScopeDispose(reset);
  watch([() => service?.value, ids], async ([owner, requested]) => {
    reset();
    if (!owner) return;
    const ticket = generation;
    const pending = requested.filter(isTenantIcon);
    async function load() {
      while (pending.length && ticket === generation) {
        const id = pending.shift()!;
        const image = await owner!.image(id).catch(() => null);
        if (image && ticket === generation) images.value[id] = URL.createObjectURL(image);
      }
    }
    await Promise.all(Array.from({ length: Math.min(4, pending.length) }, load));
  }, { immediate: true });
  return images;
}

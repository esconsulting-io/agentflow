import { inject, onScopeDispose, watchEffect, type InjectionKey, type Ref } from "vue";

export const startupReadsKey: InjectionKey<Set<symbol>> = Symbol("startup reads");
export const startupLoadingKey: InjectionKey<Readonly<Ref<boolean>>> = Symbol("startup loading");

export function holdStartupWhile(isLoading: () => boolean) {
  const reads = inject(startupReadsKey, null);
  if (!reads) return;

  const read = Symbol();
  watchEffect(() => {
    if (isLoading()) reads.add(read);
    else reads.delete(read);
  });
  onScopeDispose(() => reads.delete(read));
}

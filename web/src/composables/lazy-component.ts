import { defineAsyncComponent, defineComponent, h, inject, onScopeDispose, type Component } from "vue";
import { startupReadsKey } from "./startup-readiness";

export const AsyncChunkError = defineComponent({
  name: "AsyncChunkError",
  setup() {
    return () => h("div", { role: "alert", class: "async-chunk-error" }, [
      h("p", "This section couldn’t load. Reload the page to try again."),
      h("button", { type: "button", onClick: () => window.location.reload() }, "Reload page"),
    ]);
  },
});

export function useLazyComponents() {
  const reads = inject(startupReadsKey, null);
  const tokens = new Set<symbol>();
  const timers = new Set<ReturnType<typeof setTimeout>>();
  let disposed = false;
  onScopeDispose(() => {
    disposed = true;
    for (const timer of timers) clearTimeout(timer);
    timers.clear();
    for (const token of tokens) reads?.delete(token);
    tokens.clear();
  });
  function lazy<T extends Component>(loader: () => Promise<{ default: T }>): T {
    return defineAsyncComponent<T>({
      loader: async () => {
        const token = Symbol();
        if (!disposed) {
          tokens.add(token);
          reads?.add(token);
        }
        try {
          return await loader();
        } finally {
          if (disposed) {
            tokens.delete(token);
            reads?.delete(token);
          } else {
            const timer = setTimeout(() => {
              timers.delete(timer);
              tokens.delete(token);
              reads?.delete(token);
            }, 0);
            timers.add(timer);
          }
        }
      },
      errorComponent: AsyncChunkError,
      onError(_error, retry, fail, attempts) {
        if (attempts <= 1) retry();
        else fail();
      },
    });
  }
  return { lazy };
}

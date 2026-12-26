import { ref, watch } from "vue";
import type { AcornCollectionRef } from "@es-agentflow/acorn-ui-vue";

export function useNarrowCollection(breakpoint = 640) {
  const collectionHost = ref<AcornCollectionRef | null>(null);
  const narrow = ref(false);
  watch(collectionHost, (host, _, cleanup) => {
    if (!host?.element) return;
    const observer = new ResizeObserver(([entry]) => { narrow.value = entry.contentRect.width < breakpoint; });
    observer.observe(host.element);
    cleanup(() => observer.disconnect());
  });
  return { collectionHost, narrow };
}

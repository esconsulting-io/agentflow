import { watch, type WatchSource } from "vue";

export function panelFocusGuard(request: WatchSource<unknown>, primaryArea: () => HTMLElement | null | undefined) {
  let origin: Element | null = null;
  watch(request, next => {
    origin = next === undefined || next === null || next === false ? null : document.activeElement;
  }, { flush: "sync" });
  return () => {
    const active = document.activeElement;
    return !active || active === origin || active === document.body || !primaryArea()?.contains(active);
  };
}

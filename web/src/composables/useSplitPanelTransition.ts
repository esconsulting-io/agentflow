import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import type { SplitLayoutElement, SplitView } from "@esconsulting-io/acorn-ui-vue";

export function useSplitPanelTransition(element: () => SplitLayoutElement | null | undefined, requestedView: () => SplitView, fallback: () => HTMLElement | null) {
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const leaving = ref(false), retainedView = ref(requestedView());
  const view = computed(() => leaving.value && requestedView() === "primary" ? retainedView.value : requestedView());
  const open = computed(() => requestedView() !== "primary");
  let keyboard = false;
  let returnTarget: HTMLElement | null = null;
  let exitHadFocus = false;
  let active: { done: () => void; node: HTMLElement; host: SplitLayoutElement; entering: boolean } | null = null;
  let interrupted: { node: HTMLElement; transform: string; opacity: string } | null = null;
  const immediateExits = new WeakSet<Element>();

  function clearPose(node: HTMLElement) {
    node.style.transitionProperty = "none";
    node.style.removeProperty("transform");
    node.style.removeProperty("opacity");
    node.getAnimations?.();
    node.style.removeProperty("transition-property");
    node.removeAttribute("data-split-panel-motion");
  }
  function settle(preserve = false) {
    const run = active;
    if (!run) { if (!preserve) interrupted = null; return; }
    active = null;
    if (preserve) {
      const style = getComputedStyle(run.node);
      interrupted = { node: run.node, transform: style.transform, opacity: style.opacity };
    } else {
      interrupted = null;
      if (run.entering) clearPose(run.node);
    }
    run.done();
    if (!preserve && !active) run.host.removeAttribute("data-split-panel-transition");
  }
  function cancel() { settle(); interrupted = null; }
  function onKeydown() { keyboard = true; }
  function onPointerdown() { keyboard = false; }
  function immediateClose() {
    // Editors finish their dirty-state and focus handoff on the next tick;
    // native modal enhancers also reject unavailable ancestors while closed.
    // Retire these live owners immediately; display-only details keep the fade.
    return keyboard || Boolean(element()?.querySelector(".agents-workspace-companion :is(form, acorn-dialog, acorn-confirmation-dialog)"));
  }
  function onResize(event: Event) {
    if ((event as CustomEvent<{ phase: string }>).detail.phase === "start") cancel();
  }

  watch(requestedView, (next, previous) => {
    const visibilityChanged = (next === "primary") !== (previous === "primary");
    if (visibilityChanged && next !== "primary") {
      // Capture before Acorn changes the view and evacuates primary-pane focus.
      const target = document.activeElement;
      returnTarget = target instanceof HTMLElement && target !== document.body && target !== element() && !target.closest(".agents-workspace-companion") ? target : null;
    }
    settle(visibilityChanged && !keyboard);
    leaving.value = next === "primary" && previous !== "primary" && !immediateClose();
    if (next !== "primary") retainedView.value = next;
  }, { flush: "sync" });

  function entryTransform(host: SplitLayoutElement) {
    if (requestedView() === "companion" && window.matchMedia("(max-width: 960px)").matches) {
      return "translateY(var(--workspace-panel-enter-offset))";
    }
    const sign = (host.companionPosition === "end" ? 1 : -1) * (getComputedStyle(host).direction === "rtl" ? -1 : 1);
    const offset = requestedView() === "split" && host.hasAttribute("data-overlay-panel") ? "100%" : "var(--workspace-panel-enter-offset)";
    return `translateX(calc(${sign} * ${offset}))`;
  }
  function beforeEnter(node: Element) {
    const target = document.activeElement;
    if (!returnTarget?.isConnected) returnTarget = target instanceof HTMLElement && target !== document.body && target !== element() && !node.contains(target) ? target : null;
    (node as HTMLElement).inert = false;
    node.removeAttribute("aria-hidden");
    const host = element();
    if (host && !reducedMotion.matches) {
      const pane = node as HTMLElement;
      pane.style.transitionProperty = "none";
      pane.style.transform = interrupted?.transform ?? entryTransform(host);
      pane.style.opacity = requestedView() === "split" && host.hasAttribute("data-overlay-panel") ? "1" : interrupted?.opacity ?? "0";
    }
  }
  function beforeLeave(node: Element) {
    exitHadFocus = node.contains(document.activeElement);
    if (immediateClose()) { immediateExits.add(node); return; }
    (node as HTMLElement).inert = true;
    node.setAttribute("aria-hidden", "true");
    // Do not leave focus in retained, inaccessible content until a later frame.
    // Owners can now perform their normal next-tick handoff to the primary pane.
    if (exitHadFocus && document.activeElement instanceof HTMLElement) document.activeElement.blur();
  }
  function play(node: Element, done: () => void, entering: boolean) {
    const host = element();
    const pane = node as HTMLElement;
    if (!host || (entering ? reducedMotion.matches : immediateClose()) || typeof pane.getAnimations !== "function") {
      clearPose(pane);
      host?.removeAttribute("data-split-panel-transition");
      interrupted = null;
      done();
      return;
    }
    if (!entering) {
      const { transform, opacity } = getComputedStyle(pane);
      pane.style.transitionProperty = "none";
      pane.style.transform = transform;
      pane.style.opacity = opacity;
      pane.getAnimations();
    }
    pane.dataset.splitPanelMotion = entering ? "enter" : "leave";
    if (entering) pane.getAnimations();
    pane.style.removeProperty("transition-property");
    if (entering) pane.style.transform = "none";
    pane.style.opacity = entering ? "1" : "0";
    host.dataset.splitPanelTransition = entering ? "enter" : "leave";
    interrupted = null;
    const transitions = pane.getAnimations().filter(animation => animation instanceof CSSTransition);
    const run = { done, node: pane, host, entering };
    active = run;
    void Promise.all(transitions.map(animation => animation.finished)).then(() => { if (active === run) settle(); }, () => {});
  }
  async function afterLeave(node: Element) {
    if (immediateExits.has(node)) {
      immediateExits.delete(node);
      leaving.value = false;
      return;
    }
    const host = element();
    const before = document.activeElement;
    const ownerTarget = before instanceof HTMLElement && host?.contains(before) && !before.closest(".agents-workspace-companion") ? before : null;
    leaving.value = false;
    await nextTick();
    if (open.value || !host?.isConnected) return;
    const current = document.activeElement;
    // An owner can refine its return target while Vue/native layout settles.
    // That newer handoff wins over the target observed before the view change.
    if (current !== before && current !== returnTarget && current instanceof HTMLElement && current !== document.body && current !== host && current.isConnected && current.getClientRects().length) return;
    if (ownerTarget?.isConnected && ownerTarget.getClientRects().length && (current === document.body || current === host || host.contains(current))) {
      ownerTarget.focus({ preventScroll: true });
      return;
    }
    if (!exitHadFocus && !returnTarget) return;
    if (current !== document.body && current !== host) return;
    const target = returnTarget?.isConnected && returnTarget.getClientRects().length ? returnTarget : fallback();
    target?.focus({ preventScroll: true });
  }

  watch(element, (host, _previous, onCleanup) => {
    cancel();
    if (!host) return;
    const resize = new ResizeObserver(cancel);
    resize.observe(host);
    host.addEventListener("split-resize", onResize);
    onCleanup(() => { resize.disconnect(); host.removeEventListener("split-resize", onResize); });
  }, { flush: "post" });
  onMounted(() => {
    window.addEventListener("keydown", onKeydown, true);
    window.addEventListener("pointerdown", onPointerdown, true);
    window.addEventListener("resize", cancel);
    reducedMotion.addEventListener("change", cancel);
  });
  onBeforeUnmount(() => {
    cancel();
    window.removeEventListener("keydown", onKeydown, true);
    window.removeEventListener("pointerdown", onPointerdown, true);
    window.removeEventListener("resize", cancel);
    reducedMotion.removeEventListener("change", cancel);
  });

  return { view, open, beforeEnter, beforeLeave, enter: (node: Element, done: () => void) => play(node, done, true), leave: (node: Element, done: () => void) => play(node, done, false), afterLeave, cancel };
}

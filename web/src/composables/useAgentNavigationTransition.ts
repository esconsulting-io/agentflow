import { nextTick, onBeforeUnmount, onMounted, watch } from "vue";
import type { Ref } from "vue";

const easeOut = "cubic-bezier(0.23, 1, 0.32, 1)";
const headerDuration = 120;
const headerDelay = 60;

interface TransitionRun {
  root: HTMLElement;
  animations: Animation[];
  copies: HTMLElement[];
}

export function useAgentNavigationTransition(root: Ref<HTMLElement | null>, kind: () => string) {
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  let active: TransitionRun | null = null;
  let keyboard = false;
  let resize: ResizeObserver | undefined;

  function clear(run: TransitionRun) {
    for (const animation of run.animations) animation.cancel();
    for (const copy of run.copies) copy.remove();
    if (active === run) {
      run.root.removeAttribute("data-agent-navigation-transition");
      active = null;
    }
  }
  function cancel() { if (active) clear(active); }
  function onKeydown() { keyboard = true; }
  function onPointerdown() { keyboard = false; }

  function copyChrome(element: HTMLElement, run: TransitionRun) {
    const bounds = element.getBoundingClientRect(), origin = run.root.getBoundingClientRect();
    const layer = document.createElement("div");
    layer.className = "agents-chrome-copy";
    layer.inert = true;
    layer.setAttribute("aria-hidden", "true");
    Object.assign(layer.style, {
      left: `${bounds.left - origin.left}px`, top: `${bounds.top - origin.top}px`,
      width: `${bounds.width}px`, height: `${bounds.height}px`,
    });
    const copy = element.cloneNode(true) as HTMLElement;
    copy.removeAttribute("slot");
    for (const node of [copy, ...copy.querySelectorAll("[id]")]) node.removeAttribute("id");
    copy.style.inlineSize = "100%";
    copy.style.blockSize = "100%";
    layer.append(copy);
    run.copies.push(layer);
    run.root.append(layer);
    const scroller = element.querySelector(".agents-section-links");
    const copyScroller = copy.querySelector(".agents-section-links");
    if (scroller && copyScroller) copyScroller.scrollTop = scroller.scrollTop;
    return { layer, copy };
  }

  function animate(run: TransitionRun, element: Element | null, frames: Keyframe[], duration: number, delay = 0, easing = easeOut) {
    if (element) run.animations.push(element.animate(frames, { duration, delay, easing, fill: "both" }));
  }

  watch(kind, async (next, previous) => {
    cancel();
    const forward = previous === "list" && next === "detail";
    const backward = previous === "detail" && next === "list";
    const host = root.value;
    if ((!forward && !backward) || !host || keyboard) return;
    const navigation = host.querySelector<HTMLElement>(".agents-section-navigation");
    const previousHeader = host.querySelector<HTMLElement>(".agents-page-header");
    if (!navigation?.getClientRects().length || !previousHeader || typeof navigation.animate !== "function") return;

    const run: TransitionRun = { root: host, animations: [], copies: [] };
    active = run;
    host.dataset.agentNavigationTransition = forward ? "forward" : "backward";
    const oldBounds = previousHeader.getBoundingClientRect();
    const oldNavigation = reducedMotion.matches ? null : copyChrome(navigation, run);
    const oldHeader = reducedMotion.matches ? null : copyChrome(previousHeader, run);
    const navigationHeader = host.querySelector<HTMLElement>(".agents-section-header");
    const oldNavigationHeader = forward && navigationHeader && !reducedMotion.matches ? copyChrome(navigationHeader, run) : null;

    await nextTick();
    if (active !== run) return;
    const layout = host.querySelector(".agents-inner-work");
    const header = layout?.querySelector<HTMLElement>(".agents-page-header");
    const menu = layout?.querySelector(".agents-section-navigation-content");
    if (!layout || !header || !menu || root.value !== host) { clear(run); return; }

    const identity = header.querySelector(".agents-header-identity");
    if (reducedMotion.matches) {
      animate(run, menu, [{ opacity: 0 }, { opacity: 1 }], 100);
      animate(run, identity, [{ opacity: 0 }, { opacity: 1 }], 100);
    } else {
      const rtl = getComputedStyle(host).direction === "rtl";
      const sign = (forward ? 1 : -1) * (rtl ? -1 : 1);
      const distance = `calc(${sign} * var(--acorn-space-lg))`;
      const outgoingDistance = `calc(${-sign} * var(--acorn-space-lg))`;
      animate(run, oldNavigation?.copy.querySelector(".agents-section-navigation-content") ?? null,
        [{ transform: "translateX(0)", opacity: 1 }, { transform: `translateX(${outgoingDistance})`, opacity: 0 }], 100);
      animate(run, menu,
        [{ transform: `translateX(${distance})`, opacity: 0 }, { transform: "translateX(0)", opacity: 1 }], 140, 60);

      const bounds = header.getBoundingClientRect();
      const delta = Math.abs(bounds.width - oldBounds.width);
      const inset = rtl ? `inset(0 ${delta}px 0 0)` : `inset(0 0 0 ${delta}px)`;
      if (forward) {
        animate(run, oldHeader?.layer ?? null, [{ opacity: 1 }, { opacity: 0 }], 100);
        animate(run, oldNavigationHeader?.layer ?? null, [{ opacity: 1 }, { opacity: 0 }], 100);
        animate(run, header, [{ clipPath: inset }, { clipPath: "inset(0 0 0 0)" }], headerDuration, headerDelay);
        const identityInset = rtl ? `inset(0 0 0 ${delta}px)` : `inset(0 ${delta}px 0 0)`;
        animate(run, identity, [
          { transform: `translateX(${oldBounds.left - bounds.left}px)`, clipPath: identityInset },
          { transform: "translateX(0)", clipPath: "inset(0 0 0 0)" },
        ], headerDuration, headerDelay);
        animate(run, identity, [{ opacity: 0 }, { opacity: 1 }], headerDuration, headerDelay);
        animate(run, header.querySelector(".agents-actions"), [{ opacity: 0 }, { opacity: 1 }], headerDuration, headerDelay);
      } else {
        animate(run, oldHeader?.layer ?? null, [
          { clipPath: "inset(0 0 0 0)", opacity: 1 }, { clipPath: inset, opacity: 0 },
        ], headerDuration, headerDelay);
        animate(run, oldHeader?.copy.querySelector(".agents-header-identity") ?? null, [{ opacity: 1 }, { opacity: 0 }], 100);
        animate(run, oldHeader?.copy.querySelector(".agents-actions") ?? null, [{ opacity: 1 }, { opacity: 0 }], 100);
        animate(run, identity, [{ opacity: 0 }, { opacity: 1 }], headerDuration, headerDelay);
        animate(run, layout.querySelector(".agents-section-header"), [{ opacity: 0 }, { opacity: 1 }], headerDuration, headerDelay);
      }
    }
    await Promise.all(run.animations.map(animation => animation.finished.catch(() => {})));
    if (active === run) clear(run);
  });

  watch(root, host => {
    cancel();
    resize?.disconnect();
    if (host) resize?.observe(host);
  }, { flush: "post" });

  onMounted(() => {
    window.addEventListener("keydown", onKeydown, true);
    window.addEventListener("pointerdown", onPointerdown, true);
    window.addEventListener("resize", cancel);
    reducedMotion.addEventListener("change", cancel);
    resize = new ResizeObserver(cancel);
    if (root.value) resize.observe(root.value);
  });
  onBeforeUnmount(() => {
    cancel();
    resize?.disconnect();
    window.removeEventListener("keydown", onKeydown, true);
    window.removeEventListener("pointerdown", onPointerdown, true);
    window.removeEventListener("resize", cancel);
    reducedMotion.removeEventListener("change", cancel);
  });
}

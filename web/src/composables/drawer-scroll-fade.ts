import type { ObjectDirective } from 'vue';

const observers = new WeakMap<HTMLElement, { refresh: () => void; stop: () => void }>();
const mask = 'var(--app-drawer-scroll-fade)';

export const vDrawerScrollFade: ObjectDirective<HTMLElement> = {
  mounted(element, { arg }) {
    const slot = arg === 'panel' ? element.shadowRoot?.querySelector<HTMLSlotElement>('slot:not([name])') : null;
    const scrollElement = arg === 'panel' ? slot?.parentElement : element;
    if (!scrollElement) return;
    const viewport = scrollElement;

    let frame = 0;
    function refresh() {
      if (frame) return;
      frame = requestAnimationFrame(() => {
        frame = 0;
        const remaining = viewport.scrollHeight - viewport.clientHeight - Math.max(0, viewport.scrollTop);
        const show = viewport.clientHeight > 0 && remaining > 1 &&
          ['auto', 'scroll'].includes(getComputedStyle(viewport).overflowY);
        const nextMask = show ? mask : '';
        if (viewport.style.maskImage !== nextMask) viewport.style.maskImage = nextMask;
      });
    }

    const resize = new ResizeObserver(refresh);
    function observeContent() {
      resize.disconnect();
      resize.observe(viewport);
      for (const child of slot?.assignedElements() ?? viewport.children) resize.observe(child);
      refresh();
    }

    const children = slot ? undefined : new MutationObserver(observeContent);
    children?.observe(viewport, { childList: true });
    slot?.addEventListener('slotchange', observeContent);
    viewport.addEventListener('scroll', refresh, { passive: true });
    observeContent();

    observers.set(element, { refresh, stop() {
      cancelAnimationFrame(frame);
      resize.disconnect();
      children?.disconnect();
      slot?.removeEventListener('slotchange', observeContent);
      viewport.removeEventListener('scroll', refresh);
      viewport.style.removeProperty('mask-image');
    } });
  },
  updated(element) {
    observers.get(element)?.refresh();
  },
  beforeUnmount(element) {
    observers.get(element)?.stop();
    observers.delete(element);
  },
};

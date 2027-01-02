import { expect, test, vi } from 'vitest';
import { createApp, h, nextTick, ref, shallowRef } from 'vue';
import { ChatSurface } from '../dist/index.js';

test('Vue conversation actions follow header visibility without remounting chat', async () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const host = document.body.appendChild(document.createElement('main'));
  const surface = shallowRef<InstanceType<typeof ChatSurface>>();
  const hidden = ref(false);
  const close = vi.fn();
  const app = createApp(() => h(ChatSurface, { ref: surface, hideHeader: hidden.value }, {
    actions: () => h('button', { type: 'button', 'aria-label': 'Close chat', onClick: close }, 'Close'),
  }));

  const warnings = vi.spyOn(console, 'warn');
  app.mount(host);
  const view = surface.value!.mountLive({
    scopeKey: 'page', activeId: 'one', items: [],
    sessions: [{ id: 'one', title: 'Well', entries: [], showConversationInfo: true, info: { status: 'idle' } }],
  }, () => {}, { select: state => state.sessions[0]! });
  try {
    await nextTick();
    const panel = view.element;
    const composer = panel.querySelector('acorn-composer');
    expect(composer).toBeTruthy();
    expect(panel.querySelector('[slot="header"] h2')?.textContent).toBe('Well');
    const control = panel.querySelector<HTMLButtonElement>('button[aria-label="Close chat"]')!;
    expect(control.closest('[slot="actions"]')?.parentElement).toBe(panel);
    control.click();
    expect(close).toHaveBeenCalledOnce();
    hidden.value = true;
    await nextTick();
    expect(Array.from(panel.children).some(child => ['header', 'actions'].includes(child.slot) && !child.hasAttribute('hidden'))).toBe(false);
    expect(control.isConnected).toBe(false);
    hidden.value = false;
    await nextTick();
    expect(panel.querySelectorAll('button[aria-label="Close chat"]')).toHaveLength(1);
    expect(panel.querySelector('[data-acorn-chat-info]')?.hasAttribute('hidden')).toBe(false);
    expect(panel.querySelector('acorn-composer')).toBe(composer);
    view.dispose();
    await nextTick();
    expect(host.querySelector('acorn-panel')).toBeNull();
    expect(warnings.mock.calls.filter(([message]) => String(message).includes('[Vue warn]'))).toEqual([]);
  } finally {
    app.unmount();
    warnings.mockRestore();
    host.remove();
    vi.unstubAllGlobals();
  }
});
